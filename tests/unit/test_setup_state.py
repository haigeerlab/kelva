"""Unit tests for pure `kelva setup` state machine, DAG closure, diffing, and rendering."""

from __future__ import annotations

import unittest

from kelva.core.host_schema import HostConfigResult, ParsedPluginEntry
from kelva.core.manage_models import ComponentStatusRow, StatusReport
from kelva.core.manifest import parse_manifest
from kelva.core.models import DoctorReport, HostDoctorSummary
from kelva.core.setup_state import (
    apply_numbered_input,
    apply_setup_key,
    compute_setup_diff,
    init_setup_state,
    render_setup_confirm,
    render_setup_screen,
)

SHA = "a" * 40


def _manifest():
    return parse_manifest(
        {
            "schemaVersion": 1,
            "kitVersion": "1.2.0",
            "profiles": {
                "lite": ["arch-harness", "agent-skills"],
                "standard": ["arch-harness", "agent-skills", "autopilot"],
                "full": ["arch-harness", "agent-skills", "autopilot", "kb"],
            },
            "components": [
                {
                    "id": "arch-harness", "kind": "cli",
                    "source": {"repo": "haigeerlab/arch-harness", "commit": SHA, "tag": "v0.4.0"},
                    "contract": {"type": "semver_range", "minVersion": "0.4.0", "maxExclusive": "1.0.0"},
                    "hosts": ["agy", "claude", "codex"], "dependsOn": [], "summary": "Harness CLI",
                    "install": {"driver": "python_cli", "entryBin": "arch-harness", "packageName": "arch-harness"},
                },
                {
                    "id": "agent-skills", "kind": "upstream",
                    "source": {"repo": "example/agent-skills", "commit": SHA, "tag": "v0.6.21"},
                    "contract": {"type": "semver_range", "minVersion": "0.1.0", "maxExclusive": "2.0.0"},
                    "hosts": ["agy", "claude", "codex"], "dependsOn": [], "summary": "Skills",
                    "install": {"driver": "host_plugin", "marketplaceName": "agent-skills", "pluginName": "agent-skills"},
                },
                {
                    "id": "autopilot", "kind": "plugin",
                    "source": {"repo": "haigeerlab/autopilot-hub", "commit": SHA, "tag": "v0.3.0"},
                    "contract": {"type": "semver_range", "minVersion": "0.1.0", "maxExclusive": "2.0.0"},
                    "hosts": ["agy", "claude", "codex"], "dependsOn": ["agent-skills"], "summary": "Autopilot",
                    "install": {"driver": "host_plugin", "marketplaceName": "autopilot-marketplace", "pluginName": "autopilot"},
                },
                {
                    "id": "kb", "kind": "plugin",
                    "source": {"repo": "haigeerlab/kb-plugin", "commit": SHA, "tag": "v0.6.0"},
                    "contract": {"type": "semver_range", "minVersion": "0.1.0", "maxExclusive": "2.0.0"},
                    "hosts": ["agy", "claude", "codex"], "dependsOn": [], "summary": "KB",
                    "install": {"driver": "host_plugin", "marketplaceName": "kb-marketplace", "pluginName": "kb"},
                },
            ],
            "retiredBlacklist": [],
        }
    )


def _doctor(severity: str = "GREEN_OK", exit_code: int = 0) -> DoctorReport:
    return DoctorReport(
        kelva_version="1.2.0",
        offline=True,
        read_only_verified=True,
        severity=severity,
        exit_code=exit_code,
        profile="setup",
        hosts={
            "agy": HostDoctorSummary(schema_status="PASS"),
            "claude": HostDoctorSummary(schema_status="PASS"),
            "codex": HostDoctorSummary(schema_status="PASS"),
        },
        findings=(),
        surface_summary={},
    )


def _cfg(host: str, enabled_ids: list[str]) -> HostConfigResult:
    return HostConfigResult(
        host=host,
        schema_status="PASS",
        plugins={pid: ParsedPluginEntry(id=pid, enabled=True) for pid in enabled_ids},
        findings=(),
    )


def _status(manifest) -> StatusReport:
    rows = tuple(
        ComponentStatusRow(
            id=c.id, kind=c.kind, profiles=("full",), summary=c.summary, recommended_for="",
            host_states={"agy": "enabled"}, cli_state="cli_present" if c.kind == "cli" else None,
            contract_ok=True, installed_version=None, expected_tag=c.source.tag,
        )
        for c in manifest.components
    )
    return StatusReport(kelva_version="1.2.0", available_hosts={"agy": True, "claude": True, "codex": False}, components=rows)


class SetupStateUnitTests(unittest.TestCase):
    def test_dag_closure_on_check_and_cascade_uncheck(self) -> None:
        manifest = _manifest()
        cfgs = {"agy": _cfg("agy", []), "claude": _cfg("claude", []), "codex": _cfg("codex", [])}
        state = init_setup_state(manifest, cfgs, {"agy": True, "claude": True, "codex": False}, {}, ("agy", "claude"))
        screen = render_setup_screen(manifest, state, _status(manifest), use_ansi=False)
        self.assertNotIn("已启用", screen)
        self.assertIn("未选中", screen)
        # Move to autopilot (index 2) and toggle on -> auto-adds agent-skills
        state = apply_setup_key(manifest, state, "down")
        state = apply_setup_key(manifest, state, "down")
        state = apply_setup_key(manifest, state, "space")
        self.assertIn("autopilot", state.checked)
        self.assertIn("agent-skills", state.checked)
        self.assertIn("补齐依赖", state.notice)

        # Uncheck agent-skills (index 1) -> cascades removal of autopilot
        state = apply_setup_key(manifest, state, "up")
        state = apply_setup_key(manifest, state, "space")
        self.assertNotIn("agent-skills", state.checked)
        self.assertNotIn("autopilot", state.checked)
        self.assertIn("同步取消依赖项", state.notice)

    def test_empty_selection_short_circuits_and_presets_and_confirm_flow(self) -> None:
        manifest = _manifest()
        cfgs = {"agy": _cfg("agy", ["kb"]), "claude": _cfg("claude", ["kb"]), "codex": _cfg("codex", [])}
        state = init_setup_state(manifest, cfgs, {"agy": True, "claude": True, "codex": False}, {}, ("agy", "claude"))
        # Uncheck kb (index 3) so checked is empty -> compute_setup_diff must NOT raise MF_SCHEMA_INVALID
        state = apply_numbered_input(manifest, state, "4")
        self.assertEqual(state.checked, frozenset())
        diff = compute_setup_diff(manifest, state, _doctor(), cfgs, {})
        self.assertEqual(diff.to_add, ())
        self.assertEqual(diff.to_remove, ("kb",))
        confirm_text = render_setup_confirm(diff, use_ansi=False)
        self.assertIn("不会删除你的个人知识库", confirm_text)
        self.assertEqual(diff.to_dict()["schema"], "kelva.setup_plan/v1")

        # Confirm back ('b') preserves selection, preset 's' applies standard, enter -> default N cancels
        state = apply_setup_key(manifest, state, "enter")
        self.assertEqual(state.mode, "confirm")
        state = apply_setup_key(manifest, state, "b")
        self.assertEqual(state.mode, "select")
        state = apply_setup_key(manifest, state, "s")
        self.assertTrue(state.preset_applied)
        self.assertIn("autopilot", state.checked)
        screen_ansi = render_setup_screen(manifest, state, _status(manifest), use_ansi=True)
        self.assertIn("\033[36m", screen_ansi)
        state = apply_setup_key(manifest, state, "enter")
        state_cancel = apply_setup_key(manifest, state, "enter")
        self.assertTrue(state_cancel.cancelled)
        state_yes = apply_setup_key(manifest, state, "y")
        self.assertTrue(state_yes.confirmed)

    def test_host_picker_blocks_unavailable_and_last_host(self) -> None:
        manifest = _manifest()
        cfgs = {"agy": _cfg("agy", []), "claude": _cfg("claude", []), "codex": _cfg("codex", [])}
        state = init_setup_state(manifest, cfgs, {"agy": True, "claude": True, "codex": False}, {}, ("agy",))
        state = apply_setup_key(manifest, state, "h")
        self.assertEqual(state.mode, "hosts")
        # Try removing the only host 'agy' -> blocked
        state = apply_setup_key(manifest, state, "space")
        self.assertEqual(state.target_hosts, ("agy",))
        self.assertIn("至少保留", state.notice)
        # Move to claude -> add it; move to codex -> blocked
        state = apply_setup_key(manifest, state, "down")
        state = apply_setup_key(manifest, state, "space")
        self.assertEqual(state.target_hosts, ("agy", "claude"))
        state = apply_setup_key(manifest, state, "down")
        state = apply_setup_key(manifest, state, "space")
        self.assertEqual(state.target_hosts, ("agy", "claude"))
        self.assertIn("未检测到", state.notice)
        host_screen = render_setup_screen(manifest, state, _status(manifest), use_ansi=False)
        self.assertIn("缺失 CLI", host_screen)
        state = apply_setup_key(manifest, state, "enter")
        self.assertEqual(state.mode, "select")

    def test_numbered_input_and_blocked_diff_and_ctrl_c(self) -> None:
        manifest = _manifest()
        cfgs = {"agy": _cfg("agy", []), "claude": _cfg("claude", []), "codex": _cfg("codex", [])}
        state = init_setup_state(manifest, cfgs, {"agy": True, "claude": False, "codex": False}, {}, ("agy",))
        state = apply_numbered_input(manifest, state, "h:codex")
        self.assertIn("未选中", state.notice)
        state = apply_numbered_input(manifest, state, "h:agy")
        self.assertEqual(state.target_hosts, ("agy",))
        state = apply_numbered_input(manifest, state, "2,bad,²")
        self.assertIn("agent-skills", state.checked)
        self.assertIn("忽略无效输入", state.notice)
        self.assertIn("²", state.notice)
        state = apply_numbered_input(manifest, state, "f")
        self.assertIn("kb", state.checked)
        state = apply_numbered_input(manifest, state, "")
        self.assertEqual(state.mode, "confirm")
        state = apply_numbered_input(manifest, state, "b")
        self.assertEqual(state.mode, "select")
        state = apply_numbered_input(manifest, state, "q")
        self.assertTrue(state.cancelled)

        state2 = init_setup_state(manifest, cfgs, {"agy": True, "claude": False, "codex": False}, {}, ("agy",))
        state2 = apply_setup_key(manifest, state2, "ctrl_c")
        self.assertTrue(state2.cancelled)

        blocked = compute_setup_diff(manifest, state2, _doctor("RED_BLOCK", 2), cfgs, {})
        self.assertFalse(blocked.proceed)
        self.assertEqual(blocked.exit_code, 2)

    def test_host_switch_recomputes_diff_for_new_target_host(self) -> None:
        manifest = _manifest()
        cfgs = {"agy": _cfg("agy", ["kb"]), "claude": _cfg("claude", []), "codex": _cfg("codex", [])}
        state = init_setup_state(manifest, cfgs, {"agy": True, "claude": True, "codex": False}, {}, ("agy",))
        self.assertIn("kb", state.checked)
        # Switch target host from agy (kb installed) to claude (kb absent) while keeping kb checked.
        state = apply_numbered_input(manifest, state, "h:claude")
        diff = compute_setup_diff(manifest, state, _doctor(), cfgs, {})
        self.assertEqual(len(diff.add_ops), 1)
        self.assertEqual(diff.add_ops[0].host, "claude")
        self.assertEqual(diff.add_ops[0].component_id, "kb")
        self.assertTrue(diff.has_changes)

        # Extra state branches: confirm unknown key / hosts up & q / noop confirm text
        noop_state = init_setup_state(manifest, {"agy": _cfg("agy", []), "claude": _cfg("claude", []), "codex": _cfg("codex", [])}, {"agy": True, "claude": False, "codex": False}, {}, ("agy",))
        noop_diff = compute_setup_diff(manifest, noop_state, _doctor(), {"agy": _cfg("agy", []), "claude": _cfg("claude", []), "codex": _cfg("codex", [])}, {})
        self.assertFalse(noop_diff.has_changes)
        self.assertIn("无宿主插件变更", render_setup_confirm(noop_diff, use_ansi=False))
        h_state = apply_setup_key(manifest, noop_state, "h")
        h_state = apply_setup_key(manifest, h_state, "up")
        h_state = apply_setup_key(manifest, h_state, "z")
        h_state = apply_setup_key(manifest, h_state, "q")
        self.assertTrue(h_state.cancelled)
        c_state = apply_setup_key(manifest, noop_state, "enter")
        self.assertEqual(apply_setup_key(manifest, c_state, "z").mode, "confirm")
        self.assertTrue(apply_setup_key(manifest, c_state, "n").cancelled)
