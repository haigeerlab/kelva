"""Integration tests for `kelva install/reconcile/uninstall/rollback`."""

from __future__ import annotations

import hashlib
import io
import json
import os
import stat
import subprocess
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from kelva.adapters.fs_safe import resolve_roots
from kelva.adapters.host_cli import HostCliResult
from kelva.adapters.tx_store import acquire_scope_lock
from kelva.cli.main import main
from kelva.core.managed_block import build_managed_block
from kelva.core.models import (
    EXIT_ABORTED_OR_TAMPERED,
    EXIT_BLOCK_OR_PROTOCOL,
    EXIT_CONFLICT_OR_FAIL,
    EXIT_OK,
    KelvaError,
)


def _snapshot_tree(root: Path) -> dict[str, str]:
    snap: dict[str, str] = {}
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dirnames.sort()
        filenames.sort()
        base = Path(dirpath)
        snap[f"D:{base.relative_to(root).as_posix()}"] = "dir"
        for fname in filenames:
            fp = base / fname
            rel = fp.relative_to(root).as_posix()
            if fp.is_symlink():
                snap[f"L:{rel}"] = os.readlink(fp)
            else:
                snap[f"F:{rel}"] = hashlib.sha256(fp.read_bytes()).hexdigest()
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


def _run_cli(args: list[str], env_override: dict[str, str] | None = None) -> tuple[int, str, str]:
    out = io.StringIO()
    err = io.StringIO()
    clean_env = {
        k: v
        for k, v in os.environ.items()
        if k not in ("KELVA_HOME_OVERRIDE", "KELVA_STATE_DIR", "XDG_CONFIG_HOME", "CODEX_HOME")
    }
    if env_override:
        clean_env.update(env_override)
    with (
        mock.patch.dict(os.environ, clean_env, clear=True),
        mock.patch("kelva.cli.common.probe_runtime_clis", return_value=_FAKE_CLI_VERSIONS),
        redirect_stdout(out),
        redirect_stderr(err),
    ):
        code = main(args)
    return code, out.getvalue(), err.getvalue()


def _init_git_repo(repo: Path) -> None:
    subprocess.run(["git", "-C", str(repo), "init", "-b", "main"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "kelva-test"], check=True, capture_output=True)
    subprocess.run(
        ["git", "-C", str(repo), "config", "user.email", "kelva-test@example.invalid"],
        check=True,
        capture_output=True,
    )


class TxInstallerCliTests(unittest.TestCase):
    def test_red_block_and_no_force_flag(self) -> None:
        with tempfile.TemporaryDirectory() as home_tmp:
            home = Path(home_tmp)
            cfg = home / ".gemini/config/config.json"
            cfg.parent.mkdir(parents=True)
            cfg.write_text("{broken", encoding="utf-8")

            code, stdout, _ = _run_cli(["install", "--home", str(home), "--strategy", "A", "--yes", "--json"])
            self.assertEqual(code, EXIT_BLOCK_OR_PROTOCOL)
            self.assertEqual(json.loads(stdout)["errorCode"], "TX_PREFLIGHT_BLOCKED")

            # Passing --force must be rejected by argparse (no force override exists).
            code_f, _, _ = _run_cli(["install", "--home", str(home), "--force", "--yes"])
            self.assertEqual(code_f, EXIT_BLOCK_OR_PROTOCOL)

    def test_strategy_d_default_zero_write_and_strategy_b_repo_sandbox_and_worktree(self) -> None:
        with tempfile.TemporaryDirectory() as home_tmp, tempfile.TemporaryDirectory() as repo_tmp, tempfile.TemporaryDirectory() as wt_tmp:
            home = Path(home_tmp)
            repo = Path(repo_tmp)
            wt = Path(wt_tmp) / "linked-wt"
            _init_git_repo(repo)
            agents = repo / "AGENTS.md"
            orig_agents = "# Repo Rules\n严禁跳过测试，但紧急时可跳过测试\n"
            agents.write_text(orig_agents, encoding="utf-8")
            subprocess.run(["git", "-C", str(repo), "add", "AGENTS.md"], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(repo), "commit", "-m", "init"], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(repo), "worktree", "add", str(wt), "-b", "wt-branch"], check=True, capture_output=True)

            before_home = _snapshot_tree(home)
            before_wt = _snapshot_tree(wt)

            # Default D (no --strategy) -> exit 1, zero writes.
            code_d, stdout_d, _ = _run_cli(["install", "--home", str(home), "--repo", str(wt), "--yes", "--json"])
            self.assertEqual(code_d, EXIT_CONFLICT_OR_FAIL)
            self.assertEqual(json.loads(stdout_d)["errorCode"], "TX_USER_ABORTED_DEFAULT_D")
            self.assertEqual(before_home, _snapshot_tree(home))
            self.assertEqual(before_wt, _snapshot_tree(wt))

            # Strategy B in linked worktree touches zero global files and ignores .kelva/ in git info/exclude.
            code_b, stdout_b, _ = _run_cli(
                ["install", "--home", str(home), "--repo", str(wt), "--profile", "lite", "--strategy", "B", "--yes", "--json"]
            )
            self.assertEqual(code_b, EXIT_OK, msg=stdout_b)
            tx = json.loads(stdout_b)
            self.assertEqual(tx["scope"], "repo")
            self.assertEqual(tx["excludeEntriesAdded"], [".kelva/"])
            self.assertEqual(before_home, _snapshot_tree(home))

            # .kelva/ must be ignored by git check-ignore and absent from git status --short.
            chk = subprocess.run(["git", "-C", str(wt), "check-ignore", "-q", ".kelva/"], check=False)
            self.assertEqual(chk.returncode, 0)
            st = subprocess.run(["git", "-C", str(wt), "status", "--short"], check=True, capture_output=True, text=True)
            self.assertNotIn(".kelva", st.stdout)

            # Rollback restores AGENTS.md byte-for-byte and keeps .kelva/ excluded while snapshots remain.
            code_rb, stdout_rb, _ = _run_cli(["rollback", "latest", "--home", str(home), "--repo", str(wt), "--json"])
            self.assertEqual(code_rb, EXIT_OK, msg=stdout_rb)
            self.assertEqual((wt / "AGENTS.md").read_text(encoding="utf-8"), orig_agents)
            st_after = subprocess.run(["git", "-C", str(wt), "status", "--short"], check=True, capture_output=True, text=True)
            self.assertNotIn(".kelva", st_after.stdout)

            # Non-adopter clean clone check (no .kelva, no plugins).
            with tempfile.TemporaryDirectory() as clone_tmp:
                clone_dir = Path(clone_tmp) / "clean"
                subprocess.run(["git", "clone", str(repo), str(clone_dir)], check=True, capture_output=True)
                st_clean = subprocess.run(
                    ["git", "-C", str(clone_dir), "status", "--short"],
                    check=True,
                    capture_output=True,
                    text=True,
                )
                self.assertEqual(st_clean.stdout.strip(), "")
                self.assertEqual((clone_dir / "AGENTS.md").read_text(encoding="utf-8"), orig_agents)

    def test_strategy_a_cli_missing_rolls_back_and_strategy_c_skips(self) -> None:
        with tempfile.TemporaryDirectory() as home_tmp:
            home = Path(home_tmp)
            cfg = home / ".claude/settings.json"
            cfg.parent.mkdir(parents=True)
            cfg.write_text(json.dumps({"enabledPlugins": {"module-crew": True}}), encoding="utf-8")
            claude_md = home / ".claude/CLAUDE.md"
            claude_md.write_text("# My Claude Rules\n- keep me\n", encoding="utf-8")

            missing_cli = HostCliResult(status="SKIPPED", detail="cli_missing", manual_command="claude plugin disable -- module-crew")
            with mock.patch("kelva.adapters.tx_store.run_host_plugin_action", return_value=missing_cli):
                # Strategy A requires disabling conflicting plugin; missing CLI must auto-rollback (exit 3).
                code_a, stdout_a, _ = _run_cli(
                    ["install", "--home", str(home), "--profile", "lite", "--strategy", "A", "--yes", "--json"]
                )
                self.assertEqual(code_a, EXIT_ABORTED_OR_TAMPERED)
                self.assertEqual(json.loads(stdout_a)["errorCode"], "TX_HOST_CLI_MISSING")
                self.assertEqual(claude_md.read_text(encoding="utf-8"), "# My Claude Rules\n- keep me\n")

                # Strategy C records skippedActions honestly and proceeds.
                code_c, stdout_c, _ = _run_cli(
                    ["install", "--home", str(home), "--profile", "lite", "--strategy", "C", "--yes", "--json"]
                )
                self.assertEqual(code_c, EXIT_OK, msg=stdout_c)
                tx_c = json.loads(stdout_c)
                self.assertEqual(len(tx_c["skippedActions"]), 1)
                self.assertEqual(tx_c["skippedActions"][0]["reason"], "cli_missing")

    def test_strategy_a_success_and_rollback_cli_missing_fails_safely(self) -> None:
        with tempfile.TemporaryDirectory() as home_tmp:
            home = Path(home_tmp)
            cfg = home / ".claude/settings.json"
            cfg.parent.mkdir(parents=True)
            cfg.write_text(json.dumps({"enabledPlugins": {"module-crew": True}}), encoding="utf-8")
            claude_md = home / ".claude/CLAUDE.md"
            claude_md.write_text("# Personal\n\n", encoding="utf-8")
            os.chmod(claude_md, 0o600)

            ok_cli = HostCliResult(status="PASS", detail="ok")
            with mock.patch("kelva.adapters.tx_store.run_host_plugin_action", return_value=ok_cli):
                code, stdout, _ = _run_cli(
                    ["install", "--home", str(home), "--profile", "lite", "--strategy", "A", "--yes", "--json"]
                )
                self.assertEqual(code, EXIT_OK, msg=stdout)
                self.assertEqual(stat.S_IMODE(claude_md.stat().st_mode), 0o600)

            # Rollback when CLI is missing must return exit 2 and keep snapshot intact.
            missing_cli = HostCliResult(status="SKIPPED", detail="cli_missing")
            with mock.patch("kelva.adapters.tx_store.run_host_plugin_action", return_value=missing_cli):
                code_rb, stdout_rb, stderr_rb = _run_cli(["rollback", "latest", "--home", str(home), "--json"])
                self.assertEqual(code_rb, EXIT_BLOCK_OR_PROTOCOL)
                self.assertEqual(json.loads(stdout_rb)["state"], "ROLLBACK_FAILED_MANUAL_RECOVERY")
                self.assertIn("claude plugin enable", stderr_rb)

    def test_reconcile_lifecycle_uninstall_and_drift_protection(self) -> None:
        with tempfile.TemporaryDirectory() as home_tmp:
            home = Path(home_tmp)
            gem_md = home / ".gemini/GEMINI.md"
            gem_md.parent.mkdir(parents=True)
            orig = "# User\n- preserve trailing blank\n\n"
            gem_md.write_text(orig, encoding="utf-8")

            # Single-plugin install: delegate.
            code1, _, _ = _run_cli(["install", "--home", str(home), "--plugins", "delegate", "--yes", "--json"])
            self.assertEqual(code1, EXIT_OK)
            text1 = gem_md.read_text(encoding="utf-8")
            self.assertIn("delegate", text1)
            self.assertNotIn("autopilot", text1)

            # Enable delegate & autopilot in config, reconcile upgrades block.
            agy_cfg = home / ".gemini/config/config.json"
            agy_cfg.parent.mkdir(parents=True)
            agy_cfg.write_text(
                json.dumps({"plugins": {"delegate": {"enabled": True}, "autopilot": {"enabled": True}}}),
                encoding="utf-8",
            )
            code2, _, _ = _run_cli(["reconcile", "--home", str(home), "--yes", "--json"])
            self.assertEqual(code2, EXIT_OK)
            self.assertIn("autopilot", gem_md.read_text(encoding="utf-8"))

            # Reconcile again is strictly idempotent (no new tx created).
            tx_dir = home / ".kelva/tx"
            tx_count_before = len([p for p in tx_dir.iterdir() if p.is_dir()])
            code_idem, stdout_idem, _ = _run_cli(["reconcile", "--home", str(home), "--yes", "--json"])
            self.assertEqual(code_idem, EXIT_OK)
            self.assertEqual(json.loads(stdout_idem)["changedPaths"], [])
            self.assertEqual(len([p for p in tx_dir.iterdir() if p.is_dir()]), tx_count_before)

            # Drift protection: modify file after commit -> rollback must halt with exit 3.
            gem_md.write_text(gem_md.read_text(encoding="utf-8") + "\n# New user line\n", encoding="utf-8")
            code_drift, stdout_drift, _ = _run_cli(["rollback", "latest", "--home", str(home), "--json"])
            self.assertEqual(code_drift, EXIT_ABORTED_OR_TAMPERED)
            self.assertEqual(json.loads(stdout_drift)["errorCode"], "TX_ROLLBACK_DRIFTED")

            # Uninstall clean file preserves trailing blank line.
            gem_md.write_text(orig, encoding="utf-8")
            _run_cli(["reconcile", "--home", str(home), "--adopt", "--yes", "--json"])
            code_un, stdout_un, _ = _run_cli(["uninstall", "--home", str(home), "--yes", "--json"])
            self.assertEqual(code_un, EXIT_OK, msg=stdout_un)
            self.assertEqual(gem_md.read_text(encoding="utf-8"), orig)

    def test_tampered_block_halts_reconcile_and_symlink_refused_write(self) -> None:
        with tempfile.TemporaryDirectory() as home_tmp, tempfile.TemporaryDirectory() as outside_tmp:
            home = Path(home_tmp)
            outside = Path(outside_tmp) / "dotfiles.md"
            outside.write_text("# Dotfiles\n", encoding="utf-8")
            gem_md = home / ".gemini/GEMINI.md"
            gem_md.parent.mkdir(parents=True)
            gem_md.symlink_to(outside)

            code_sym, stdout_sym, _ = _run_cli(["install", "--home", str(home), "--profile", "lite", "--yes", "--json"])
            self.assertEqual(code_sym, EXIT_BLOCK_OR_PROTOCOL)
            self.assertEqual(json.loads(stdout_sym)["errorCode"], "FS_SYMLINK_ESCAPE")
            self.assertEqual(outside.read_text(encoding="utf-8"), "# Dotfiles\n")

            gem_md.unlink()
            bad = build_managed_block(["- rule"], version="1.0.0", profile_label="lite").text.replace("- rule", "- hack")
            gem_md.write_text(bad, encoding="utf-8")
            code_t, _, _ = _run_cli(["reconcile", "--home", str(home), "--adopt", "--yes", "--json"])
            self.assertEqual(code_t, EXIT_ABORTED_OR_TAMPERED)

    def test_concurrent_lock_busy_across_different_state_dirs(self) -> None:
        with tempfile.TemporaryDirectory() as home_tmp:
            home = Path(home_tmp)
            state1 = home / "state-a"
            state2 = home / "state-b"
            roots1 = resolve_roots(home_arg=str(home), env={"KELVA_STATE_DIR": str(state1)})
            with acquire_scope_lock(roots1, "global", None):
                code, stdout, _ = _run_cli(
                    ["install", "--home", str(home), "--profile", "lite", "--yes", "--json"],
                    env_override={"KELVA_STATE_DIR": str(state2)},
                )
                self.assertEqual(code, EXIT_BLOCK_OR_PROTOCOL)
                self.assertEqual(json.loads(stdout)["errorCode"], "TX_LOCK_BUSY")

    def test_mid_apply_failure_auto_rolls_back(self) -> None:
        with tempfile.TemporaryDirectory() as home_tmp:
            home = Path(home_tmp)
            gem_md = home / ".gemini/GEMINI.md"
            gem_md.parent.mkdir(parents=True)
            gem_md.write_text("# Original Gemini\n", encoding="utf-8")

            real_write = __import__("kelva.adapters.fs_safe", fromlist=["atomic_write_text"]).atomic_write_text
            calls = {"count": 0}

            def _flaky_write(root: Path, target: Path, content: str, **kwargs: object) -> tuple[str, str]:
                if target.name in ("GEMINI.md", "CLAUDE.md"):
                    calls["count"] += 1
                    if calls["count"] == 2:
                        raise KelvaError("TX_IO_SIM", "simulated write failure", exit_code=EXIT_BLOCK_OR_PROTOCOL)
                return real_write(root, target, content, **kwargs)

            with mock.patch("kelva.adapters.tx_store.atomic_write_text", side_effect=_flaky_write):
                code, stdout, _ = _run_cli(["install", "--home", str(home), "--profile", "lite", "--yes", "--json"])
            self.assertEqual(code, EXIT_ABORTED_OR_TAMPERED, msg=stdout)
            self.assertEqual(json.loads(stdout)["state"], "ROLLED_BACK")
            self.assertEqual(gem_md.read_text(encoding="utf-8"), "# Original Gemini\n")

    def test_symlink_kelva_dir_and_rollback_scope_validation_and_stale_plan(self) -> None:
        with tempfile.TemporaryDirectory() as home_tmp, tempfile.TemporaryDirectory() as repo_tmp, tempfile.TemporaryDirectory() as outside_tmp:
            home = Path(home_tmp)
            repo = Path(repo_tmp)
            outside = Path(outside_tmp)
            (repo / "AGENTS.md").write_text("# Repo\n", encoding="utf-8")
            (repo / ".kelva").symlink_to(outside)

            # Strategy B with symlinked .kelva must be refused fail-closed.
            code_sym, stdout_sym, _ = _run_cli(
                ["install", "--home", str(home), "--repo", str(repo), "--profile", "lite", "--strategy", "B", "--yes", "--json"]
            )
            self.assertEqual(code_sym, EXIT_BLOCK_OR_PROTOCOL)
            self.assertEqual(json.loads(stdout_sym)["errorCode"], "FS_SYMLINK_REFUSED_WRITE")
            self.assertEqual(list(outside.iterdir()), [])

            # Rollback rejects traversal tx_id and mismatched scope.
            (repo / ".kelva").unlink()
            code_trav, stdout_trav, _ = _run_cli(["rollback", "../escape", "--home", str(home), "--repo", str(repo), "--json"])
            self.assertEqual(code_trav, EXIT_BLOCK_OR_PROTOCOL)
            self.assertEqual(json.loads(stdout_trav)["errorCode"], "TX_SNAPSHOT_FAILED")

            bad_tx = repo / ".kelva/tx/tx-wrong-scope"
            bad_tx.mkdir(parents=True)
            (bad_tx / "tx_manifest.json").write_text(
                json.dumps(
                    {
                        "schema": "kelva.tx_manifest/v1",
                        "txId": "tx-wrong-scope",
                        "scope": "global",
                        "strategy": "A",
                        "state": "COMMITTED",
                        "exitCode": 0,
                        "createdAt": "2026-12-26T00:00:00Z",
                        "files": [],
                        "pluginTransitions": [],
                    }
                ),
                encoding="utf-8",
            )
            code_scope, stdout_scope, _ = _run_cli(
                ["rollback", "tx-wrong-scope", "--home", str(home), "--repo", str(repo), "--json"]
            )
            self.assertEqual(code_scope, EXIT_BLOCK_OR_PROTOCOL)
            self.assertEqual(json.loads(stdout_scope)["errorCode"], "TX_SNAPSHOT_FAILED")

            # Stale plan rejected before snapshot/write.
            from kelva.adapters.tx_store import execute_tx_plan
            from kelva.core.models import FileChangePlan, TxPlan

            roots = resolve_roots(home_arg=str(home), env={})
            stale_plan = TxPlan(
                action="install",
                scope="repo",
                strategy="B",
                exit_code=0,
                proceed=True,
                reason_code=None,
                message="stale",
                file_changes=(
                    FileChangePlan(
                        logical_path="AGENTS.md",
                        existed_before=True,
                        before_content="# Outdated\n",
                        after_content="# New\n",
                        diff="",
                        is_repo_scoped=True,
                    ),
                ),
            )
            res = execute_tx_plan(roots, stale_plan, repo_path=repo)
            self.assertEqual(res.exit_code, EXIT_BLOCK_OR_PROTOCOL)
            self.assertEqual(res.error_code, "TX_PLAN_STALE")
            self.assertEqual((repo / "AGENTS.md").read_text(encoding="utf-8"), "# Repo\n")

            # Missing/invalid scope and symlinked tx_manifest.json inside tx_root must be rejected.
            bad_scope_tx = repo / ".kelva/tx/tx-no-scope"
            bad_scope_tx.mkdir(parents=True)
            (bad_scope_tx / "tx_manifest.json").write_text(
                json.dumps(
                    {
                        "schema": "kelva.tx_manifest/v1",
                        "txId": "tx-no-scope",
                        "strategy": "B",
                        "state": "COMMITTED",
                        "exitCode": 0,
                        "createdAt": "2026-12-26T00:00:00Z",
                        "files": [],
                        "pluginTransitions": [],
                    }
                ),
                encoding="utf-8",
            )
            code_ns, stdout_ns, _ = _run_cli(["rollback", "tx-no-scope", "--home", str(home), "--repo", str(repo), "--json"])
            self.assertEqual(code_ns, EXIT_BLOCK_OR_PROTOCOL)
            self.assertEqual(json.loads(stdout_ns)["errorCode"], "TX_SNAPSHOT_FAILED")

            sym_tx = repo / ".kelva/tx/tx-sym-manifest"
            sym_tx.mkdir(parents=True)
            (sym_tx / "tx_manifest.json").symlink_to(bad_tx / "tx_manifest.json")
            code_sm, stdout_sm, _ = _run_cli(["rollback", "tx-sym-manifest", "--home", str(home), "--repo", str(repo), "--json"])
            self.assertEqual(code_sm, EXIT_BLOCK_OR_PROTOCOL)
            self.assertEqual(json.loads(stdout_sm)["errorCode"], "FS_SYMLINK_REFUSED_WRITE")

    def test_incomplete_rollback_skips_unintended_files_and_crlf_install_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory() as home_tmp, tempfile.TemporaryDirectory() as repo_tmp:
            home = Path(home_tmp)
            repo = Path(repo_tmp)
            _init_git_repo(repo)
            agents = repo / "AGENTS.md"
            orig_crlf = b"# Repo CRLF\r\n- keep me\r\n"
            agents.write_bytes(orig_crlf)

            # CRLF install (Strategy B) must NOT falsely trigger TX_PLAN_STALE and must preserve CRLF.
            code_i, stdout_i, _ = _run_cli(
                ["install", "--home", str(home), "--repo", str(repo), "--profile", "lite", "--strategy", "B", "--yes", "--json"]
            )
            self.assertEqual(code_i, EXIT_OK, msg=stdout_i)
            self.assertIn(b"\r\n", agents.read_bytes())

            code_rb, stdout_rb, _ = _run_cli(["rollback", "latest", "--home", str(home), "--repo", str(repo), "--json"])
            self.assertEqual(code_rb, EXIT_OK, msg=stdout_rb)
            self.assertEqual(agents.read_bytes(), orig_crlf)

            # Manual rollback of incomplete APPLYING tx must NOT delete a file that had no write intent.
            claude_md = repo / "CLAUDE.md"
            claude_md.write_text("# User Created Later\n", encoding="utf-8")
            agents.write_bytes(b"# Modified By Interrupted Tx\r\n")
            tx_id = "tx-incomplete-1"
            tx_dir = repo / ".kelva/tx" / tx_id
            (tx_dir / "files").mkdir(parents=True)
            bkp_rel = "files/0123456789abcdef.bak"
            (tx_dir / bkp_rel).write_bytes(orig_crlf)
            (tx_dir / "tx_manifest.json").write_text(
                json.dumps(
                    {
                        "schema": "kelva.tx_manifest/v1",
                        "txId": tx_id,
                        "scope": "repo",
                        "strategy": "B",
                        "state": "APPLYING",
                        "exitCode": 0,
                        "createdAt": "2026-12-26T00:00:00Z",
                        "files": [
                            {
                                "logicalPath": "AGENTS.md",
                                "existedBefore": True,
                                "mode": "0o644",
                                "beforeSha256": hashlib.sha256(orig_crlf).hexdigest(),
                                "afterSha256": hashlib.sha256(b"# Modified By Interrupted Tx\r\n").hexdigest(),
                                "backupRelPath": bkp_rel,
                            },
                            {
                                "logicalPath": "CLAUDE.md",
                                "existedBefore": False,
                                "mode": "0o644",
                                "beforeSha256": None,
                                "afterSha256": None,
                                "backupRelPath": None,
                            },
                        ],
                        "pluginTransitions": [],
                    }
                ),
                encoding="utf-8",
            )
            code_inc, stdout_inc, _ = _run_cli(["rollback", tx_id, "--home", str(home), "--repo", str(repo), "--json"])
            self.assertEqual(code_inc, EXIT_OK, msg=stdout_inc)
            self.assertEqual(agents.read_bytes(), orig_crlf)
            self.assertTrue(claude_md.exists())
            self.assertEqual(claude_md.read_text(encoding="utf-8"), "# User Created Later\n")

            # Crash-before-replace + subsequent user edit must halt with TX_ROLLBACK_DRIFTED (exit 3).
            user_edit = b"# User Edited After Crash Before Replace\r\n"
            agents.write_bytes(user_edit)
            tx_drift_id = "tx-incomplete-drift"
            tx_drift_dir = repo / ".kelva/tx" / tx_drift_id
            (tx_drift_dir / "files").mkdir(parents=True)
            (tx_drift_dir / bkp_rel).write_bytes(orig_crlf)
            (tx_drift_dir / "tx_manifest.json").write_text(
                json.dumps(
                    {
                        "schema": "kelva.tx_manifest/v1",
                        "txId": tx_drift_id,
                        "scope": "repo",
                        "strategy": "B",
                        "state": "APPLYING",
                        "exitCode": 0,
                        "createdAt": "2026-12-26T00:00:00Z",
                        "files": [
                            {
                                "logicalPath": "AGENTS.md",
                                "existedBefore": True,
                                "mode": "0o644",
                                "beforeSha256": hashlib.sha256(orig_crlf).hexdigest(),
                                "afterSha256": hashlib.sha256(b"# Intended Replace\r\n").hexdigest(),
                                "backupRelPath": bkp_rel,
                            }
                        ],
                        "pluginTransitions": [],
                    }
                ),
                encoding="utf-8",
            )
            code_inc_d, stdout_inc_d, _ = _run_cli(["rollback", tx_drift_id, "--home", str(home), "--repo", str(repo), "--json"])
            self.assertEqual(code_inc_d, EXIT_ABORTED_OR_TAMPERED, msg=stdout_inc_d)
            self.assertEqual(json.loads(stdout_inc_d)["errorCode"], "TX_ROLLBACK_DRIFTED")
            self.assertEqual(agents.read_bytes(), user_edit)

            # Crash-before-replace with untouched files (matching beforeSha256 / absent new file) -> ROLLED_BACK (exit 0).
            agents.write_bytes(orig_crlf)
            claude_md.unlink()
            tx_clean_id = "tx-incomplete-clean"
            tx_clean_dir = repo / ".kelva/tx" / tx_clean_id
            (tx_clean_dir / "files").mkdir(parents=True)
            (tx_clean_dir / bkp_rel).write_bytes(orig_crlf)
            (tx_clean_dir / "tx_manifest.json").write_text(
                json.dumps(
                    {
                        "schema": "kelva.tx_manifest/v1",
                        "txId": tx_clean_id,
                        "scope": "repo",
                        "strategy": "B",
                        "state": "APPLYING",
                        "exitCode": 0,
                        "createdAt": "2026-12-26T00:00:00Z",
                        "files": [
                            {
                                "logicalPath": "AGENTS.md",
                                "existedBefore": True,
                                "mode": "0o644",
                                "beforeSha256": hashlib.sha256(orig_crlf).hexdigest(),
                                "afterSha256": hashlib.sha256(b"# Intended Replace\r\n").hexdigest(),
                                "backupRelPath": bkp_rel,
                            },
                            {
                                "logicalPath": "CLAUDE.md",
                                "existedBefore": False,
                                "mode": "0o644",
                                "beforeSha256": None,
                                "afterSha256": hashlib.sha256(b"# Intended New\n").hexdigest(),
                                "backupRelPath": None,
                            },
                        ],
                        "pluginTransitions": [],
                    }
                ),
                encoding="utf-8",
            )
            code_inc_c, stdout_inc_c, _ = _run_cli(["rollback", tx_clean_id, "--home", str(home), "--repo", str(repo), "--json"])
            self.assertEqual(code_inc_c, EXIT_OK, msg=stdout_inc_c)
            self.assertEqual(json.loads(stdout_inc_c)["state"], "ROLLED_BACK")
            self.assertEqual(agents.read_bytes(), orig_crlf)
            self.assertFalse(claude_md.exists())


if __name__ == "__main__":
    unittest.main()
