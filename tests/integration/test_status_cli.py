"""Isolated evidence checks for Kelva status and list."""

import io
import json
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from kelva.core.models import EXIT_BLOCK_OR_PROTOCOL, EXIT_OK
from tests.integration.test_plugin_manager_cli import _build_env, _run_kelva, _snapshot_tree


class StatusCliTests(unittest.TestCase):
    def test_status_separates_package_contract_and_host_evidence(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            env = _build_env(home, home / "bin")
            claude = home / ".claude/plugins/delegate"
            codex = home / ".codex/plugins/cache/delegate-marketplace/delegate"
            agy = home / ".gemini/config"
            agy.mkdir(parents=True)
            (agy / "config.json").write_text('{"plugins":{"delegate":{"enabled":true}}}')
            for directory, host, version in ((claude, "claude", "0.24.1"), (codex / "0.24.0", "codex", "0.24.0")):
                meta = directory / f".{host}-plugin"
                meta.mkdir(parents=True)
                (meta / "plugin.json").write_text(json.dumps({"name": "delegate", "version": version}))
                (directory / "interface.json").write_text('{"interface":"1.15"}')
            (home / ".claude/settings.json").write_text('{"enabledPlugins":{"delegate@delegate-marketplace":true}}')
            (home / ".codex/config.toml").write_text('[plugins."delegate@delegate-marketplace"]\nenabled = true\n')

            def row() -> dict:
                code, out, err = _run_kelva(["status", "--json"], env=env)
                self.assertEqual(code, EXIT_OK, err)
                return next(c for c in json.loads(out)["components"] if c["id"] == "delegate")

            before = _snapshot_tree(home)
            result = row()
            self.assertIsNone(result["installedVersion"])
            hosts = result["hostEvidence"]
            self.assertEqual(hosts["claude"]["packageVersion"], "0.24.1")
            self.assertEqual(hosts["claude"]["interfaceVersion"], "1.15")
            self.assertTrue(hosts["claude"]["contractOk"])
            self.assertEqual(hosts["codex"]["packageVersion"], "0.24.0")
            self.assertEqual(hosts["agy"]["metadata"], "unknown")
            self.assertIsNone(hosts["agy"]["contractOk"])
            _, text, _ = _run_kelva(["list"], env=env)
            for hint in ("安装未确认", "宿主版本不一致", "0.24.1", "0.24.0", "1.15", "已检测到 CLI", "运行状态未验证"):
                self.assertIn(hint, text)
            self.assertNotIn("已就绪", text)
            self.assertEqual(_snapshot_tree(home), before)

            (home / ".codex/config.toml").write_text('[plugins."delegate@other"]\nenabled = true\n')
            self.assertIsNone(row()["hostEvidence"]["codex"]["packageVersion"])
            (home / ".codex/config.toml").write_text('[plugins."delegate@delegate-marketplace"]\nenabled = true\n')
            plugin = codex / "0.24.0/.codex-plugin/plugin.json"
            plugin.write_text('{"name":"other","version":"9.9.9"}')
            wrong = row()["hostEvidence"]["codex"]
            self.assertIsNone(wrong["packageVersion"])
            self.assertIsNone(wrong["contractOk"])
            plugin.write_text('{"name":"delegate","version":"0.24.0"}')
            (codex / "0.24.0/interface.json").write_text('{"interface":"1.12"}')
            self.assertFalse(row()["hostEvidence"]["codex"]["contractOk"])
            shutil.copytree(codex / "0.24.0", codex / "0.24.2")
            ambiguous = row()
            self.assertIsNone(ambiguous["installedVersion"])
            self.assertEqual(ambiguous["hostEvidence"]["codex"]["metadata"], "ambiguous")
            self.assertIsNone(ambiguous["hostEvidence"]["codex"]["packageVersion"])
            self.assertIsNone(ambiguous["hostEvidence"]["codex"]["contractOk"])

    def test_status_cli_presence_and_interface_are_not_package_versions(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            directory = home / ".gemini/config/plugins/delegate"
            directory.mkdir(parents=True)
            (directory / "interface.json").write_text('{"interface":"1.15"}')
            env = _build_env(home, home / "bin")
            _, out, _ = _run_kelva(["status", "--json"], env=env)
            rows = {c["id"]: c for c in json.loads(out)["components"]}
            self.assertIsNone(rows["arch-harness"]["installedVersion"])
            self.assertIsNone(rows["delegate"]["installedVersion"])
            self.assertEqual(rows["delegate"]["hostEvidence"]["agy"]["interfaceVersion"], "1.15")
            meta = directory / ".antigravity-plugin"
            meta.mkdir()
            (meta / "plugin.json").write_text('{"version":"0.24.1"}')
            _, out, _ = _run_kelva(["status", "--json"], env=env)
            rows = {c["id"]: c for c in json.loads(out)["components"]}
            self.assertEqual(rows["delegate"]["installedVersion"], "0.24.1")
            (directory / "interface.json").unlink()
            (home / ".gemini/config/config.json").write_text('{"plugins":{"delegate":{"enabled":true}}}')
            _, out, _ = _run_kelva(["status", "--json"], env=env)
            row = next(c for c in json.loads(out)["components"] if c["id"] == "delegate")
            self.assertEqual(row["hostStates"]["agy"], "version_drift")
            self.assertIs(row["contractOk"], False)
            _, text, _ = _run_kelva(["status"], env=env)
            self.assertIn("契约未确认", text)
            self.assertIn("预检已降级", text)

    def test_status_cache_is_boundary_checked_and_not_used_by_setup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "home"
            market = home / ".codex/plugins/cache/delegate-marketplace"
            market.mkdir(parents=True)
            (market / "delegate").symlink_to(Path(tmp))
            (home / ".codex/config.toml").write_text('[plugins."delegate@delegate-marketplace"]\nenabled = true\n')
            env = _build_env(home, home / "bin")
            code, out, _ = _run_kelva(["status", "--json"], env=env)
            self.assertEqual(code, EXIT_BLOCK_OR_PROTOCOL)
            self.assertEqual(json.loads(out)["errorCode"], "FS_SYMLINK_ESCAPE")
            with mock.patch("sys.stdin", io.StringIO("q\n")):
                code, out, err = _run_kelva(["setup", "--plain"], env=env)
            self.assertEqual(code, EXIT_OK, err)
