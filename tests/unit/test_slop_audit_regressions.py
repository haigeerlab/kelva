"""Regression tests for all 12 high/medium confirmed bugs from the read-only Slop Audit."""

from __future__ import annotations

import io
import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from typing import Any
from unittest import mock

from kelva.adapters import fs_safe, host_cli, live_smoke, repo_exclude, runtime_probe, tx_store
from kelva.adapters.fs_safe import resolve_roots
from kelva.cli import main as cli_main
from kelva.core.host_schema import HostConfigResult, ParsedPluginEntry, parse_codex_config
from kelva.core.manifest import parse_manifest
from kelva.core.models import (
    DoctorReport,
    HostDoctorSummary,
    KelvaError,
    PluginTransitionRecord,
)
from kelva.core.setup_state import apply_setup_key, compute_setup_diff, init_setup_state

SHA = "a" * 40


def _sample_manifest():
    return parse_manifest(
        {
            "schemaVersion": 1,
            "kitVersion": "1.2.5",
            "profiles": {
                "lite": ["agent-skills"],
                "standard": ["agent-skills", "autopilot"],
            },
            "components": [
                {
                    "id": "agent-skills",
                    "kind": "upstream",
                    "source": {"repo": "example/agent-skills", "commit": SHA, "tag": "v1.0.0"},
                    "contract": {"type": "semver_range", "minVersion": "0.1.0", "maxExclusive": "2.0.0"},
                    "hosts": ["agy", "claude", "codex"],
                    "dependsOn": [],
                    "summary": "Skills",
                    "install": {
                        "driver": "host_plugin",
                        "marketplaceName": "agent-skills",
                        "pluginName": "agent-skills",
                    },
                },
                {
                    "id": "autopilot",
                    "kind": "plugin",
                    "source": {"repo": "haigeerlab/autopilot-hub", "commit": SHA, "tag": "v0.2.4"},
                    "contract": {"type": "semver_range", "minVersion": "0.1.0", "maxExclusive": "2.0.0"},
                    "hosts": ["agy", "claude", "codex"],
                    "dependsOn": ["agent-skills"],
                    "summary": "Autopilot",
                    "install": {
                        "driver": "host_plugin",
                        "marketplaceName": "autopilot-marketplace",
                        "pluginName": "autopilot",
                    },
                },
            ],
            "retiredBlacklist": [],
        }
    )


def _green_doctor() -> DoctorReport:
    return DoctorReport(
        kelva_version="1.2.5",
        offline=True,
        read_only_verified=True,
        severity="GREEN_OK",
        exit_code=0,
        profile="setup",
        hosts={
            "agy": HostDoctorSummary(schema_status="PASS"),
            "claude": HostDoctorSummary(schema_status="PASS"),
            "codex": HostDoctorSummary(schema_status="PASS"),
        },
        findings=(),
        surface_summary={},
    )


def _init_temp_git_repo(repo_dir: Path) -> None:
    repo_dir.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q", str(repo_dir)], check=True)
    subprocess.run(["git", "-C", str(repo_dir), "config", "user.email", "test@example.com"], check=True)
    subprocess.run(["git", "-C", str(repo_dir), "config", "user.name", "Test User"], check=True)


class SlopAuditRegressionTests(unittest.TestCase):
    def setUp(self) -> None:
        clean_env = {
            k: v
            for k, v in os.environ.items()
            if k not in ("KELVA_HOME_OVERRIDE", "KELVA_STATE_DIR", "XDG_CONFIG_HOME", "CODEX_HOME")
        }
        patcher = mock.patch.dict(os.environ, clean_env, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_01_cmd_install_repo_strategy_b_vs_global_strategy_a(self) -> None:
        manifest = _sample_manifest()
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            home = tmp_path / "home"
            repo = tmp_path / "repo"
            src_root = tmp_path / "src"
            home.mkdir()
            src_root.mkdir()
            _init_temp_git_repo(repo)
            (repo / "AGENTS.md").write_text("# Repo Guide\n", encoding="utf-8")
            manifest_path = tmp_path / "manifest.json"
            manifest_path.write_text("{}", encoding="utf-8")

            stdout_b = io.StringIO()
            with (
                mock.patch("kelva.cli.manage.load_manifest", return_value=manifest),
                redirect_stdout(stdout_b),
            ):
                rc_b = cli_main.main([
                    "install",
                    "--manifest", str(manifest_path),
                    "--home", str(home),
                    "--repo", str(repo),
                    "--profile", "lite",
                    "--source-root", str(src_root),
                    "--strategy", "B",
                    "--yes",
                    "--json",
                ])
            self.assertEqual(rc_b, 0, stdout_b.getvalue())
            self.assertIn("kelva:managed:begin", (repo / "AGENTS.md").read_text(encoding="utf-8"))

            # Audit finding slice_6_cli-01 turned out to be a false positive:
            # strategies A/C operate on global rule files only (tx_planner.py:212).
            repo_a = tmp_path / "repo_a"
            _init_temp_git_repo(repo_a)
            (repo_a / "AGENTS.md").write_text("# Repo A\n", encoding="utf-8")
            stdout_a = io.StringIO()
            with (
                mock.patch("kelva.cli.manage.load_manifest", return_value=manifest),
                mock.patch("kelva.cli.manage._execute_plugin_ops", return_value=(False, [], [], [])),
                mock.patch("kelva.cli.manage.detect_available_host_clis", return_value={"agy": False, "claude": False, "codex": False}),
                redirect_stdout(stdout_a),
            ):
                rc_a = cli_main.main([
                    "install",
                    "--manifest", str(manifest_path),
                    "--home", str(home),
                    "--repo", str(repo_a),
                    "--profile", "lite",
                    "--source-root", str(src_root),
                    "--strategy", "A",
                    "--yes",
                    "--json",
                ])
            self.assertEqual(rc_a, 0, stdout_a.getvalue())
            payload_a = json.loads(stdout_a.getvalue())
            self.assertEqual(payload_a.get("scope"), "global")
            self.assertEqual((repo_a / "AGENTS.md").read_text(encoding="utf-8"), "# Repo A\n")

    def test_02_plugin_transition_record_from_dict_fails_closed(self) -> None:
        bad_cases = [
            {"host": "unknown", "plugin": "kb", "before": "absent", "after": "enabled"},
            {"host": 123, "plugin": "kb", "before": "absent", "after": "enabled"},
            {"host": "codex", "plugin": "kb", "before": "bogus", "after": "enabled"},
            {"host": "codex", "plugin": "kb", "before": "absent", "after": "bogus"},
            {"host": "codex", "plugin": "", "before": "absent", "after": "enabled"},
            {"host": "codex", "plugin": 42, "before": "absent", "after": "enabled"},
            {"host": "codex", "plugin": "kb", "before": "absent", "after": "enabled", "intentRecorded": "false"},
            {"host": "codex", "plugin": "kb", "before": "absent", "after": "enabled", "confirmed": "false"},
        ]
        for payload in bad_cases:
            with self.subTest(payload=payload):
                with self.assertRaises(ValueError):
                    PluginTransitionRecord.from_dict(payload)

        # Non-object transition record fails closed via tx_store loader as TX_SNAPSHOT_FAILED.
        non_obj: Any = None
        with self.assertRaises(ValueError):
            PluginTransitionRecord.from_dict(non_obj)
        with tempfile.TemporaryDirectory() as tmp:
            tx_dir = Path(tmp) / "tx1"
            tx_dir.mkdir()
            (tx_dir / "tx_manifest.json").write_text(
                json.dumps({
                    "txId": "tx1",
                    "scope": "global",
                    "strategy": "A",
                    "state": "COMMITTED",
                    "exitCode": 0,
                    "createdAt": "2026-12-30T00:00:00Z",
                    "files": [],
                    "pluginTransitions": [None],
                }),
                encoding="utf-8",
            )
            with self.assertRaises(KelvaError) as ctx:
                tx_store._load_manifest(tx_dir)
            self.assertEqual(ctx.exception.code, "TX_SNAPSHOT_FAILED")

        # Corrupted APPLYING snapshot blocks new execute_tx_plan instead of being silently skipped.
        with tempfile.TemporaryDirectory() as tmp:
            iso_home = Path(tmp) / "home"
            repo = Path(tmp) / "repo"
            iso_home.mkdir()
            repo.mkdir()
            (repo / "AGENTS.md").write_text("# Old\n", encoding="utf-8")
            bad_tx_dir = repo / ".kelva" / "tx" / "tx-corrupt-applying"
            bad_tx_dir.mkdir(parents=True)
            (bad_tx_dir / "tx_manifest.json").write_text(
                json.dumps({
                    "txId": "tx-corrupt-applying",
                    "scope": "repo",
                    "strategy": "B",
                    "state": "APPLYING",
                    "exitCode": 0,
                    "createdAt": "2026-12-30T00:00:00Z",
                    "files": [],
                    "pluginTransitions": [{"host": "codex", "plugin": "kb", "before": "absent", "after": "enabled", "intentRecorded": "false"}],
                }),
                encoding="utf-8",
            )
            roots = resolve_roots(home_arg=str(iso_home))
            from kelva.core.models import FileChangePlan, TxPlan
            plan = TxPlan(
                action="install",
                scope="repo",
                strategy="B",
                exit_code=0,
                proceed=True,
                reason_code=None,
                message="test",
                file_changes=(
                    FileChangePlan(
                        logical_path="AGENTS.md",
                        existed_before=True,
                        before_content="# Old\n",
                        after_content="# New\n",
                        diff="",
                        is_repo_scoped=True,
                    ),
                ),
            )
            res = tx_store.execute_tx_plan(roots, plan, repo_path=repo)
            self.assertEqual(res.error_code, "TX_SNAPSHOT_FAILED")
            self.assertIn("tx-corrupt-applying", res.message)
            self.assertEqual((repo / "AGENTS.md").read_text(encoding="utf-8"), "# Old\n")

    def test_03_toml_fallback_single_line_multiline_strings(self) -> None:
        esc_close = parse_codex_config('other = """a \\""" # still"""\n', force_py310_fallback=True)
        self.assertEqual(esc_close.schema_status, "PASS", esc_close.findings)

        decoded = parse_codex_config('sandbox_mode = """read-\\nonly"""\n', force_py310_fallback=True)
        self.assertEqual(decoded.schema_status, "PASS", decoded.findings)
        self.assertEqual(decoded.sandbox_mode, "read-\nonly")

        bad_esc = parse_codex_config('sandbox_mode = """\\q"""\n', force_py310_fallback=True)
        self.assertEqual(bad_esc.schema_status, "FAIL")

        non_rel_skip = parse_codex_config('other = """\\q"""\n', force_py310_fallback=True)
        self.assertEqual(non_rel_skip.schema_status, "PASS", non_rel_skip.findings)

        adj_toml = 'sandbox_mode = """example\\""""\n'
        adj = parse_codex_config(adj_toml, force_py310_fallback=True)
        self.assertEqual(adj.schema_status, "PASS", adj.findings)
        self.assertEqual(adj.sandbox_mode, 'example"')
        if sys.version_info >= (3, 11):
            self.assertEqual(adj, parse_codex_config(adj_toml, force_py310_fallback=False))

        literal = parse_codex_config("sandbox_mode = '''read-\\nonly'''\n", force_py310_fallback=True)
        self.assertEqual(literal.schema_status, "PASS", literal.findings)
        self.assertEqual(literal.sandbox_mode, "read-\\nonly")

    def test_04_toml_fallback_preserves_multiline_string_in_non_relevant_array(self) -> None:
        toml_with_ml_in_array = 'foo = [\n  """\n  hello\n  """,\n]\n'
        ok = parse_codex_config(toml_with_ml_in_array, force_py310_fallback=True)
        self.assertEqual(ok.schema_status, "PASS", ok.findings)

    def test_05_setup_round_trip_toggle_on_disabled_plugin_does_not_remove(self) -> None:
        manifest = _sample_manifest()
        cfgs = {
            "agy": HostConfigResult(
                host="agy",
                schema_status="PASS",
                plugins={"agent-skills": ParsedPluginEntry(id="agent-skills", enabled=False)},
                findings=(),
            ),
            "claude": HostConfigResult(host="claude", schema_status="PASS", plugins={}, findings=()),
            "codex": HostConfigResult(host="codex", schema_status="PASS", plugins={}, findings=()),
        }
        state = init_setup_state(manifest, cfgs, {"agy": True, "claude": False, "codex": False}, {}, ("agy",))
        self.assertNotIn("agent-skills", state.initial_checked)
        # Toggle ON then back OFF
        state = apply_setup_key(manifest, state, "space")
        self.assertIn("agent-skills", state.checked)
        state = apply_setup_key(manifest, state, "space")
        self.assertEqual(state.checked, state.initial_checked)
        diff = compute_setup_diff(manifest, state, _green_doctor(), cfgs, {})
        self.assertEqual(diff.to_remove, ())
        self.assertEqual(diff.to_add, ())

    def test_06_fs_safe_handles_eloop_in_parent_dir(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            loop = root / "loop"
            os.symlink(str(loop), str(loop))
            with self.assertRaises(KelvaError) as ctx1:
                fs_safe.refuse_if_symlink_target(root, loop / "file.txt")
            self.assertEqual(ctx1.exception.code, "FS_SYMLINK_ESCAPE")
            with self.assertRaises(KelvaError) as ctx2:
                fs_safe.safe_unlink_file(root, loop / "file.txt")
            self.assertEqual(ctx2.exception.code, "FS_SYMLINK_ESCAPE")

    def test_07_tx_store_exclude_rejects_symlink_and_isolates_git(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            outside = tmp_path / "outside.txt"
            outside.write_text("SECRET\n", encoding="utf-8")
            repo = tmp_path / "repo"
            _init_temp_git_repo(repo)
            exclude = repo / ".git" / "info" / "exclude"
            exclude.unlink(missing_ok=True)
            os.symlink(str(outside), str(exclude))

            with self.assertRaises(KelvaError):
                repo_exclude._ensure_repo_exclude_entry(repo)
            with self.assertRaises(KelvaError):
                repo_exclude._remove_repo_exclude_entries(repo, (".kelva/",))

            calls: list[tuple[list[str], dict[str, object]]] = []

            class _FakeProc:
                returncode = 0
                pid = 99999

                def communicate(self, timeout=None):
                    return b"", b""

            def fake_popen(cmd, **kwargs):
                calls.append((list(cmd), dict(kwargs)))
                return _FakeProc()

            repo2 = tmp_path / "repo2"
            _init_temp_git_repo(repo2)
            with (
                mock.patch.dict(os.environ, {"GIT_DIR": "/tmp/evil-git-dir"}, clear=False),
                mock.patch("kelva.adapters.repo_exclude.subprocess.Popen", side_effect=fake_popen),
            ):
                repo_exclude._run_repo_git(repo2, ["check-ignore", "-q", ".kelva/"])
            self.assertEqual(len(calls), 1)
            cmd_run, popen_kw = calls[0]
            self.assertIn("core.fsmonitor=false", cmd_run)
            self.assertIn("core.hooksPath=/dev/null", cmd_run)
            env_used = popen_kw.get("env")
            self.assertIsInstance(env_used, dict)
            if isinstance(env_used, dict):
                self.assertNotIn("GIT_DIR", env_used)
                self.assertNotEqual(env_used.get("GIT_CONFIG_GLOBAL"), "/dev/null")

            # Preserve raw non-UTF-8 bytes and permissions (with and without trailing newline).
            repo3 = tmp_path / "repo3"
            _init_temp_git_repo(repo3)
            exc3 = repo3 / ".git" / "info" / "exclude"
            for raw_prefix in (b"# \xff\xfe raw-bytes\n*.tmp\n", b"# \xff\xfe raw\n*.tmp"):
                with self.subTest(raw_prefix=raw_prefix):
                    exc3.write_bytes(raw_prefix)
                    os.chmod(exc3, 0o600)
                    added, leading_nl = repo_exclude._ensure_repo_exclude_entry_with_meta(repo3)
                    self.assertEqual(added, (".kelva/",))
                    after_add = exc3.read_bytes()
                    self.assertTrue(after_add.startswith(raw_prefix))
                    self.assertIn(b".kelva/\n", after_add)
                    self.assertEqual(stat.S_IMODE(exc3.stat().st_mode), 0o600)
                    repo_exclude._remove_repo_exclude_entries(repo3, added, leading_newline=leading_nl)
                    self.assertEqual(exc3.read_bytes(), raw_prefix)
                    self.assertEqual(stat.S_IMODE(exc3.stat().st_mode), 0o600)

            # Git launch/timeout failures must fail closed (TX_SNAPSHOT_FAILED) instead of committing.
            from kelva.core.models import FileChangePlan, TxPlan

            iso_home = tmp_path / "iso-home-git-fail"
            iso_home.mkdir()
            roots_fail = resolve_roots(home_arg=str(iso_home))
            repo4 = tmp_path / "repo4"
            _init_temp_git_repo(repo4)
            (repo4 / "AGENTS.md").write_text("# Keep\n", encoding="utf-8")
            fail_plan = TxPlan(
                action="install",
                scope="repo",
                strategy="B",
                exit_code=0,
                proceed=True,
                reason_code=None,
                message="git-fail",
                file_changes=(
                    FileChangePlan(
                        logical_path="AGENTS.md",
                        existed_before=True,
                        before_content="# Keep\n",
                        after_content="# Changed\n",
                        diff="",
                        is_repo_scoped=True,
                    ),
                ),
            )
            class _TimeoutProc:
                pid = 99999

                def __init__(self, *args, **kwargs):
                    pass

                def communicate(self, timeout=None):
                    if timeout is not None:
                        raise subprocess.TimeoutExpired(cmd="git", timeout=timeout)
                    return b"", b""

            for side_effect in (OSError("git missing"), _TimeoutProc):
                with self.subTest(side_effect=side_effect):
                    with (
                        mock.patch("kelva.adapters.repo_exclude.subprocess.Popen", side_effect=side_effect),
                        mock.patch("kelva.adapters.repo_exclude.os.killpg"),
                    ):
                        with self.assertRaises(KelvaError) as ctx_tx:
                            tx_store.execute_tx_plan(roots_fail, fail_plan, repo_path=repo4)
                        self.assertEqual(ctx_tx.exception.code, "TX_SNAPSHOT_FAILED")
                        self.assertEqual((repo4 / "AGENTS.md").read_text(encoding="utf-8"), "# Keep\n")
                        with self.assertRaises(KelvaError) as ctx_rm:
                            repo_exclude._remove_repo_exclude_entries(repo, (".kelva/",))
                        self.assertEqual(ctx_rm.exception.code, "TX_SNAPSHOT_FAILED")

    def test_08_live_smoke_child_env_strips_host_override_vars(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            roots = resolve_roots(home_arg=tmp)
            fake_env = {
                "ANTIGRAVITY_CONFIG_DIR": "/fake/agy",
                "GEMINI_CONFIG_DIR": "/fake/gem",
                "CLAUDE_CONFIG_DIR": "/fake/claude",
            }
            with mock.patch.dict(os.environ, fake_env, clear=False):
                child = live_smoke._build_child_env(roots)
            self.assertNotIn("ANTIGRAVITY_CONFIG_DIR", child)
            self.assertNotIn("GEMINI_CONFIG_DIR", child)
            self.assertEqual(child.get("CLAUDE_CONFIG_DIR"), str(roots.home / ".claude"))

            # Default host config dir symlinked outside isolated home must fail closed.
            outside_cfg = Path(tmp) / "outside-codex"
            outside_cfg.mkdir()
            iso_home = Path(tmp) / "iso-home"
            iso_home.mkdir()
            os.symlink(str(outside_cfg), str(iso_home / ".codex"))
            iso_roots = resolve_roots(home_arg=str(iso_home))
            with mock.patch("kelva.adapters.live_smoke.shutil.which", return_value="/bin/echo"):
                blocked, _, reason = live_smoke.run_live_probes("codex", roots=iso_roots)
            self.assertTrue(blocked)
            self.assertEqual(reason, "live_isolation_escape")

    def test_09_runtime_probe_kills_pgroup_before_tempdir_cleanup(self) -> None:
        events: list[str] = []

        class _TimeoutProc:
            pid = 12345
            returncode = -9

            def __init__(self, *args, **kwargs):
                self.calls = 0

            def communicate(self, timeout=None):
                self.calls += 1
                if self.calls == 1:
                    raise subprocess.TimeoutExpired(cmd="fake", timeout=timeout or 1.0)
                return "", ""

        orig_exit = runtime_probe.tempfile.TemporaryDirectory.__exit__

        def tracked_exit(self_td, exc_type, exc_val, exc_tb):
            events.append("td_exit")
            return orig_exit(self_td, exc_type, exc_val, exc_tb)

        def tracked_killpg(pid, sig):
            events.append("killpg")

        with (
            mock.patch("kelva.adapters.runtime_probe.subprocess.Popen", side_effect=_TimeoutProc),
            mock.patch("kelva.adapters.runtime_probe.os.killpg", side_effect=tracked_killpg),
            mock.patch.object(runtime_probe.tempfile.TemporaryDirectory, "__exit__", tracked_exit),
        ):
            rc, out = runtime_probe._run_isolated_probe("/bin/echo", "--version", timeout_sec=0.1)
        self.assertIsNone(rc)
        self.assertEqual(out, "")
        self.assertIn("killpg", events)
        self.assertIn("td_exit", events)
        self.assertLess(events.index("killpg"), events.index("td_exit"))

    def test_10_format_manual_plugin_command_codex_enable_vs_disable(self) -> None:
        self.assertEqual(
            host_cli.format_manual_plugin_command("codex", "enable", "delegate@haigeerlab"),
            "codex plugin add -- delegate@haigeerlab",
        )
        # Locked contract: codex disable has no native command so remove stays honest.
        self.assertEqual(
            host_cli.format_manual_plugin_command("codex", "disable", "delegate@haigeerlab"),
            "codex plugin remove -- delegate@haigeerlab",
        )

    def test_11_run_host_plugin_install_missing_cli_commands_and_selector_order(self) -> None:
        manifest = _sample_manifest()
        comp = manifest.component_map()["agent-skills"]
        with tempfile.TemporaryDirectory() as tmp:
            slot = Path(tmp) / "slot"
            slot.mkdir()
            with mock.patch("kelva.adapters.host_cli.shutil.which", return_value=None):
                codex_res = host_cli.run_host_plugin_install("codex", comp, slot)
                claude_res = host_cli.run_host_plugin_install("claude", comp, slot)
                agy_res = host_cli.run_host_plugin_install("agy", comp, slot)
                self.assertEqual(codex_res.status, "SKIPPED")
                self.assertEqual(
                    codex_res.manual_command,
                    "codex plugin add -- agent-skills@agent-skills",
                )
                self.assertEqual(claude_res.status, "SKIPPED")
                self.assertEqual(
                    claude_res.manual_command,
                    "claude plugin install -- agent-skills@agent-skills",
                )
                self.assertEqual(agy_res.status, "SKIPPED")
                self.assertIn(str(slot.resolve(strict=False)), agy_res.manual_command)

                bad_comp = parse_manifest({
                    "schemaVersion": 1,
                    "kitVersion": "1.2.5",
                    "profiles": {"lite": ["bad-one"]},
                    "components": [{
                        "id": "bad-one",
                        "kind": "plugin",
                        "source": {"repo": "example/bad-one", "commit": SHA, "tag": "v1.0.0"},
                        "contract": {"type": "semver_range", "minVersion": "0.1.0", "maxExclusive": "2.0.0"},
                        "hosts": ["agy", "claude", "codex"],
                        "dependsOn": [],
                        "summary": "Bad",
                        "install": {"driver": "host_plugin", "marketplaceName": "m", "pluginName": "bad-one"},
                    }],
                    "retiredBlacklist": [],
                }).component_map()["bad-one"]
                with mock.patch("kelva.adapters.host_cli.format_host_plugin_selector", return_value="-bad"):
                    bad_res = host_cli.run_host_plugin_install("claude", bad_comp, slot)
                self.assertEqual(bad_res.status, "FAIL")
                self.assertEqual(bad_res.detail, "invalid_plugin_selector")

    def test_12_cli_smoke_offline_traces_rejects_symlink_escape(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            home = tmp_path / "home"
            traces = tmp_path / "traces"
            outside = tmp_path / "secret.jsonl"
            home.mkdir()
            traces.mkdir()
            outside.write_text('{"tool":"Read","args":{"path":"x"}}\n', encoding="utf-8")
            os.symlink(str(outside), str(traces / "0A.jsonl"))

            stdout_buf = io.StringIO()
            stderr_buf = io.StringIO()
            with redirect_stdout(stdout_buf), redirect_stderr(stderr_buf):
                rc = cli_main.main([
                    "smoke",
                    "--host", "codex",
                    "--traces", str(traces),
                    "--json",
                    "--home", str(home),
                ])
            self.assertEqual(rc, 2)
            payload = json.loads(stdout_buf.getvalue())
            self.assertEqual(payload.get("errorCode"), "FS_SYMLINK_ESCAPE")
            self.assertNotIn("Traceback", stderr_buf.getvalue())


if __name__ == "__main__":
    unittest.main()
