"""Integration tests for `kelva doctor` CLI with strict isolated HOME and 0-byte guarantees."""

from __future__ import annotations

import hashlib
import io
import json
import os
import subprocess
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from kelva.cli.main import main
from kelva.core.managed_block import build_managed_block
from kelva.core.models import (
    EXIT_ABORTED_OR_TAMPERED,
    EXIT_BLOCK_OR_PROTOCOL,
    EXIT_CONFLICT_OR_FAIL,
    EXIT_OK,
)


def _snapshot_tree(root: Path) -> dict[str, str]:
    """Capture relative file/symlink listing and content SHA-256 digests."""
    snap: dict[str, str] = {}
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dirnames.sort()
        filenames.sort()
        base = Path(dirpath)
        rel_dir = base.relative_to(root).as_posix()
        snap[f"D:{rel_dir}"] = "dir"
        for fname in filenames:
            fpath = base / fname
            rel_file = fpath.relative_to(root).as_posix()
            if fpath.is_symlink():
                snap[f"L:{rel_file}"] = os.readlink(fpath)
            else:
                snap[f"F:{rel_file}"] = hashlib.sha256(fpath.read_bytes()).hexdigest()
    return snap


_FAKE_CLI_VERSIONS: dict[str, str | None] = {
    "git": "git version 2.45.0",
    "gh": "gh version 2.50.0",
    "ruff": "ruff 0.10.0",
    "node": "v22.0.0",
    "arch-harness": "present",
    "role-hub": None,
    "claude": None,
    "codex": None,
}


def _run_doctor(
    args: list[str],
    env_override: dict[str, str] | None = None,
    *,
    real_runtime_probe: bool = False,
) -> tuple[int, str, str]:
    out = io.StringIO()
    err = io.StringIO()
    clean_env = {k: v for k, v in os.environ.items() if k not in ("KELVA_HOME_OVERRIDE", "KELVA_STATE_DIR", "XDG_CONFIG_HOME", "CODEX_HOME")}
    if env_override:
        clean_env.update(env_override)
    if real_runtime_probe:
        with mock.patch.dict(os.environ, clean_env, clear=True), redirect_stdout(out), redirect_stderr(err):
            code = main(["doctor", *args])
    else:
        with (
            mock.patch.dict(os.environ, clean_env, clear=True),
            mock.patch("kelva.cli.common.probe_runtime_clis", return_value=_FAKE_CLI_VERSIONS),
            redirect_stdout(out),
            redirect_stderr(err),
        ):
            code = main(["doctor", *args])
    return code, out.getvalue(), err.getvalue()


class DoctorCliTests(unittest.TestCase):
    def test_clean_isolated_home_and_repo_zero_bytes_changed(self) -> None:
        with tempfile.TemporaryDirectory() as home_tmp, tempfile.TemporaryDirectory() as repo_tmp:
            home = Path(home_tmp)
            repo = Path(repo_tmp)
            (repo / "AGENTS.md").write_text("# Sample Repo\n- 严禁跳过测试\n- 不允许绕过 Spec\n", encoding="utf-8")

            # Initialize a temporary git repo with explicit identity (global useConfigOnly=true).
            subprocess.run(["git", "-C", str(repo), "init", "-b", "main"], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(repo), "config", "user.name", "kelva-test"], check=True, capture_output=True)
            subprocess.run(
                ["git", "-C", str(repo), "config", "user.email", "kelva-test@example.invalid"],
                check=True,
                capture_output=True,
            )

            before_home = _snapshot_tree(home)
            before_repo = _snapshot_tree(repo)
            code, stdout, stderr = _run_doctor(
                ["--home", str(home), "--repo", str(repo), "--json"], real_runtime_probe=True
            )
            self.assertEqual(code, EXIT_OK, msg=stderr + stdout)
            report = json.loads(stdout)
            self.assertEqual(report["schema"], "kelva.doctor_report/v1")
            self.assertEqual(report["severity"], "GREEN_OK")
            self.assertTrue(report["readOnlyVerified"])
            self.assertEqual(before_home, _snapshot_tree(home))
            self.assertEqual(before_repo, _snapshot_tree(repo))

    def test_isolation_env_escape_blocked(self) -> None:
        with tempfile.TemporaryDirectory() as home_tmp, tempfile.TemporaryDirectory() as outside_tmp:
            for env_key in ("XDG_CONFIG_HOME", "CODEX_HOME", "KELVA_STATE_DIR"):
                code, stdout, _ = _run_doctor(
                    ["--home", home_tmp, "--json"],
                    env_override={env_key: outside_tmp},
                )
                self.assertEqual(code, EXIT_BLOCK_OR_PROTOCOL, msg=env_key)
                self.assertEqual(json.loads(stdout)["errorCode"], "FS_ISOLATION_ESCAPE")

    def test_escaping_symlink_in_plugins_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as home_tmp, tempfile.TemporaryDirectory() as outside_tmp:
            home = Path(home_tmp)
            outside_file = Path(outside_tmp) / "secret.txt"
            outside_file.write_text("TOP_SECRET", encoding="utf-8")
            plugins_dir = home / ".claude" / "plugins"
            plugins_dir.mkdir(parents=True)
            (plugins_dir / "escape-plugin").symlink_to(outside_tmp)

            code, stdout, _ = _run_doctor(["--home", str(home), "--json"])
            self.assertEqual(code, EXIT_BLOCK_OR_PROTOCOL)
            self.assertEqual(json.loads(stdout)["errorCode"], "FS_SYMLINK_ESCAPE")

    def test_p2_corrupted_and_unknown_schema(self) -> None:
        with tempfile.TemporaryDirectory() as home_tmp:
            home = Path(home_tmp)
            cfg = home / ".gemini/config/config.json"
            cfg.parent.mkdir(parents=True)
            cfg.write_text("{corrupted", encoding="utf-8")
            code, stdout, _ = _run_doctor(["--home", str(home), "--json"])
            self.assertEqual(code, EXIT_BLOCK_OR_PROTOCOL)
            self.assertEqual(json.loads(stdout)["findings"][0]["code"], "P2_CONFIG_CORRUPTED")

            cfg.write_text(json.dumps({"plugins": []}), encoding="utf-8")
            code2, stdout2, _ = _run_doctor(["--home", str(home), "--json"])
            self.assertEqual(code2, EXIT_BLOCK_OR_PROTOCOL)
            self.assertEqual(json.loads(stdout2)["findings"][0]["code"], "P2_HOST_SCHEMA_UNKNOWN")

    def test_p3_p4_p5_p6_conflicts_and_zero_byte_mutation(self) -> None:
        with tempfile.TemporaryDirectory() as home_tmp, tempfile.TemporaryDirectory() as repo_tmp:
            home = Path(home_tmp)
            repo = Path(repo_tmp)

            # AGY config with retired plugin + delegate enabled.
            agy_cfg = home / ".gemini/config/config.json"
            agy_cfg.parent.mkdir(parents=True)
            agy_cfg.write_text(
                json.dumps(
                    {
                        "userSettings": {"apiKey": "sk-secret1234567890abcdef"},
                        "plugins": {
                            "agent-skills-lite": {"enabled": True},
                            "delegate": {"enabled": True},
                        },
                    }
                ),
                encoding="utf-8",
            )
            # Delegate plugin with incompatible interface.json (1.10 < 1.15).
            del_dir = home / ".gemini/config/plugins/delegate"
            del_dir.mkdir(parents=True)
            (del_dir / "interface.json").write_text(json.dumps({"interface": "1.10"}), encoding="utf-8")

            # Two plugins with colliding English/Chinese Skill descriptions.
            for pname, desc in (
                ("alpha", "Systematic code review quality audit checklist"),
                ("beta", "Systematic code review quality audit guide"),
            ):
                sk = home / ".gemini/config/plugins" / pname / "skills/rev/SKILL.md"
                sk.parent.mkdir(parents=True)
                sk.write_text(f"---\nname: rev-{pname}\ndescription: {desc}\n---\n", encoding="utf-8")

            # Repo rule with adversative contradiction.
            (repo / "AGENTS.md").write_text("严禁跳过测试，但紧急时可跳过测试\n", encoding="utf-8")

            before_home = _snapshot_tree(home)
            before_repo = _snapshot_tree(repo)
            code, stdout, _ = _run_doctor(["--home", str(home), "--repo", str(repo), "--json"])
            self.assertEqual(code, EXIT_CONFLICT_OR_FAIL)
            report = json.loads(stdout)
            codes = {f["code"] for f in report["findings"]}
            self.assertIn("P3_RETIRED_PLUGIN", codes)
            self.assertIn("P4_CONTRACT_MISMATCH", codes)
            self.assertIn("P5_SKILL_COLLISION", codes)
            self.assertIn("P6_RULE_CONTRADICTION", codes)
            self.assertNotIn("sk-secret1234567890abcdef", stdout)
            self.assertEqual(before_home, _snapshot_tree(home))
            self.assertEqual(before_repo, _snapshot_tree(repo))

    def test_p6_tampered_block_returns_exit_3(self) -> None:
        with tempfile.TemporaryDirectory() as home_tmp:
            home = Path(home_tmp)
            gem_md = home / ".gemini/GEMINI.md"
            gem_md.parent.mkdir(parents=True)
            block = build_managed_block(["- rule"], version="1.0.0", profile_label="lite")
            gem_md.write_text(block.text.replace("- rule", "- tampered"), encoding="utf-8")

            code, stdout, _ = _run_doctor(["--home", str(home), "--json"])
            self.assertEqual(code, EXIT_ABORTED_OR_TAMPERED)
            self.assertEqual(json.loads(stdout)["findings"][0]["code"], "P6_BLOCK_TAMPERED")

    def test_p7_whole_command_deny_vs_subcommand_allow(self) -> None:
        with tempfile.TemporaryDirectory() as home_tmp:
            home = Path(home_tmp)
            settings = home / ".claude/settings.json"
            settings.parent.mkdir(parents=True)
            settings.write_text(
                json.dumps({"permissions": {"deny": ["Bash(git push --force:*)"]}}),
                encoding="utf-8",
            )
            code_ok, _, _ = _run_doctor(["--home", str(home), "--json"])
            self.assertEqual(code_ok, EXIT_OK)

            settings.write_text(
                json.dumps({"permissions": {"deny": ["Bash(python3:*)"]}}),
                encoding="utf-8",
            )
            code_blk, stdout_blk, _ = _run_doctor(["--home", str(home), "--json"])
            self.assertEqual(code_blk, EXIT_BLOCK_OR_PROTOCOL)
            self.assertEqual(json.loads(stdout_blk)["findings"][0]["code"], "P7_CORE_CMD_DENIED")

    def test_online_flag_returns_skipped_when_offline(self) -> None:
        with tempfile.TemporaryDirectory() as home_tmp:
            home = Path(home_tmp)
            with mock.patch("kelva.adapters.online_check.urllib.request.urlopen", side_effect=OSError("no network")):
                code, stdout, _ = _run_doctor(["--home", str(home), "--online", "--json"])
            self.assertEqual(code, EXIT_OK)
            report = json.loads(stdout)
            self.assertFalse(report["offline"])
            self.assertTrue(report["onlineCheck"].startswith("SKIPPED:"))

    def test_early_failure_redacts_local_paths(self) -> None:
        cases = (
            ("/srv/private/acquisition/myrepo", ("/srv/", "private", "acquisition", "myrepo")),
            ("/Users/sampleuser/Private Work/missing-repo", ("sampleuser", "Private", "Work", "missing-repo")),
        )
        for missing_repo, forbidden_tokens in cases:
            code_j, stdout_j, _ = _run_doctor(["--repo", missing_repo, "--json"])
            self.assertEqual(code_j, EXIT_BLOCK_OR_PROTOCOL)
            for token in forbidden_tokens:
                self.assertNotIn(token, stdout_j, msg=missing_repo)

            code_t, _, stderr_t = _run_doctor(["--repo", missing_repo])
            self.assertEqual(code_t, EXIT_BLOCK_OR_PROTOCOL)
            for token in forbidden_tokens:
                self.assertNotIn(token, stderr_t, msg=missing_repo)

    def test_single_host_plugins_and_t4_enumeration_no_false_positive(self) -> None:
        with tempfile.TemporaryDirectory() as home_tmp:
            home = Path(home_tmp)
            agy_cfg = home / ".gemini/config/config.json"
            agy_cfg.parent.mkdir(parents=True)
            agy_cfg.write_text(
                json.dumps({"plugins": {"agy-fast": {"enabled": True}, "delegate": {"enabled": True}}}),
                encoding="utf-8",
            )
            claude_cfg = home / ".claude/settings.json"
            claude_cfg.parent.mkdir(parents=True)
            claude_cfg.write_text(
                json.dumps({"enabledPlugins": {"delegate": True}}),
                encoding="utf-8",
            )
            codex_cfg = home / ".codex/config.toml"
            codex_cfg.parent.mkdir(parents=True)
            codex_cfg.write_text(
                '[plugins."box"]\nenabled = true\n[plugins."delegate"]\nenabled = true\n',
                encoding="utf-8",
            )
            gem_md = home / ".gemini/GEMINI.md"
            gem_md.write_text("- 通用自动驾驶、T4 门禁、低风险 auto-merge\n", encoding="utf-8")

            code_ok, stdout_ok, stderr_ok = _run_doctor(["--home", str(home), "--json"])
            self.assertEqual(code_ok, EXIT_OK, msg=stderr_ok + stdout_ok)
            self.assertEqual(json.loads(stdout_ok)["severity"], "GREEN_OK")

            # Missing cross-host component `delegate` on claude still reports P3_HOST_ASYMMETRY.
            claude_cfg.write_text(json.dumps({"enabledPlugins": {"delegate": False}}), encoding="utf-8")
            code_asym, stdout_asym, _ = _run_doctor(["--home", str(home), "--json"])
            self.assertEqual(code_asym, EXIT_CONFLICT_OR_FAIL)
            asym = [f for f in json.loads(stdout_asym)["findings"] if f["code"] == "P3_HOST_ASYMMETRY"]
            self.assertEqual([f["evidence"]["plugin"] for f in asym], ["delegate"])


if __name__ == "__main__":
    unittest.main()
