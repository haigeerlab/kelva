"""Isolated integration tests for Kelva V1.1 plugin manager (zero network, fake host CLIs)."""

from __future__ import annotations

import copy
import io
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from kelva.adapters.fs_safe import resolve_roots
from kelva.adapters.host_cli import run_host_plugin_action
from kelva.adapters.source_cache import ensure_source_slot, verify_source_slot
from kelva.cli.main import main
from kelva.core.manifest import parse_manifest
from kelva.core.models import EXIT_CONFLICT_OR_FAIL, EXIT_OK, KelvaError

_FAKE_CLI_VERSIONS: dict[str, str | None] = {
    "git": "git version 2.45.0",
    "gh": "gh version 2.50.0",
    "ruff": "ruff 0.10.0",
    "node": "v22.0.0",
    "arch-harness": "present",
    "role-hub": None,
    "claude": "claude 1.0.0",
    "codex": "codex 1.0.0",
}

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
OFFICIAL_MANIFEST_PATH = REPO_ROOT / "manifests" / "kelva.json"


def _init_git_repo(repo_dir: Path, *, plugin_id: str = "delegate", market: str = "delegate-marketplace") -> str:
    """Create a local test Git repo with explicit identity and return its 40-char commit SHA."""
    repo_dir.mkdir(parents=True, exist_ok=True)
    plugin_root = repo_dir / "plugins" / plugin_id
    (plugin_root / ".antigravity-plugin").mkdir(parents=True, exist_ok=True)
    (plugin_root / ".antigravity-plugin" / "plugin.json").write_text(
        json.dumps({"name": plugin_id, "version": "0.24.1"}), encoding="utf-8"
    )
    (plugin_root / "interface.json").write_text(
        json.dumps({"interfaceVersion": "1.15"}), encoding="utf-8"
    )
    (repo_dir / ".claude-plugin").mkdir(parents=True, exist_ok=True)
    (repo_dir / ".claude-plugin" / "marketplace.json").write_text(
        json.dumps({"name": market, "plugins": [{"name": plugin_id, "source": f"./plugins/{plugin_id}"}]}),
        encoding="utf-8",
    )
    git = shutil.which("git") or "git"
    subprocess.run([git, "init", "-b", "main"], cwd=repo_dir, check=True, stdout=subprocess.DEVNULL)
    subprocess.run([git, "config", "user.name", "Test"], cwd=repo_dir, check=True)
    subprocess.run([git, "config", "user.email", "test@example.com"], cwd=repo_dir, check=True)
    subprocess.run([git, "add", "."], cwd=repo_dir, check=True)
    subprocess.run([git, "commit", "-m", "init"], cwd=repo_dir, check=True, stdout=subprocess.DEVNULL)
    proc = subprocess.run([git, "rev-parse", "HEAD"], cwd=repo_dir, check=True, capture_output=True, text=True)
    return proc.stdout.strip()


def _write_fake_host_clis(bin_dir: Path, log_file: Path, *, fail_host: str | None = None) -> None:
    """Create isolated fake agy/claude/codex executables that mutate $HOME configs only."""
    bin_dir.mkdir(parents=True, exist_ok=True)
    git_bin = shutil.which("git")
    if git_bin and not (bin_dir / "git").exists():
        (bin_dir / "git").symlink_to(git_bin)

    script_template = '''#!{py}
import json, os, sys
from pathlib import Path

host = {host!r}
log_path = Path({log_path!r})
fail_host = {fail_host!r}
args = sys.argv[1:]
if args == ["--version"]:
    print(f"{{host}} 1.0.0")
    sys.exit(0)
with log_path.open("a", encoding="utf-8") as fh:
    fh.write(json.dumps({{"host": host, "args": args}}) + "\\n")

if fail_host == host and len(args) >= 2 and args[0] == "plugin" and args[1] in ("install", "add"):
    sys.stderr.write("simulated host failure\\n")
    sys.exit(1)

home = Path(os.environ["HOME"])
if host == "agy":
    cfg_path = home / ".gemini/config/config.json"
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    data = json.loads(cfg_path.read_text(encoding="utf-8")) if cfg_path.exists() else {{"plugins": {{}}}}
    plugins = data.setdefault("plugins", {{}})
    if len(args) >= 3 and args[0] == "plugin":
        act = args[1]
        if act == "install":
            name = Path(args[2]).name
            plugins[name] = {{"enabled": True, "version": "0.24.1"}}
        elif act == "uninstall":
            plugins.pop(args[2], None)
        elif act == "enable":
            plugins.setdefault(args[2], {{}})["enabled"] = True
        elif act == "disable":
            plugins.setdefault(args[2], {{}})["enabled"] = False
    cfg_path.write_text(json.dumps(data), encoding="utf-8")
elif host == "claude":
    cfg_dir = Path(os.environ.get("CLAUDE_CONFIG_DIR") or (home / ".claude"))
    cfg_path = cfg_dir / "settings.json"
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    data = json.loads(cfg_path.read_text(encoding="utf-8")) if cfg_path.exists() else {{"enabledPlugins": {{}}}}
    ep = data.setdefault("enabledPlugins", {{}})
    if len(args) >= 4 and args[0] == "plugin" and args[1] == "marketplace" and args[2] == "add":
        mkt_flag = cfg_dir / ".mkt_added"
        if mkt_flag.exists():
            sys.stderr.write("marketplace already exists\\n")
            sys.exit(1)
        mkt_flag.write_text(args[3], encoding="utf-8")
    elif len(args) >= 4 and args[0] == "plugin" and args[1] == "marketplace" and args[2] == "list":
        mkt_flag = cfg_dir / ".mkt_added"
        if mkt_flag.exists():
            print(json.dumps([{{"name": "delegate-marketplace", "source": mkt_flag.read_text(encoding="utf-8").strip()}}]))
        else:
            print("[]")
    elif len(args) >= 3 and args[0] == "plugin":
        act = args[1]
        target = args[3] if (len(args) >= 4 and args[2] == "--") else args[2]
        if act == "enable" and "@" not in target:
            sys.stderr.write("short plugin name rejected for enable\\n")
            sys.exit(1)
        if act == "install":
            ep[target] = True
        elif act == "uninstall":
            ep.pop(target, None)
        elif act == "enable":
            ep[target] = True
        elif act == "disable":
            ep[target] = False
    cfg_path.write_text(json.dumps(data), encoding="utf-8")
elif host == "codex":
    cfg_path = Path(os.environ.get("CODEX_HOME") or (home / ".codex")) / "config.toml"
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    lines = cfg_path.read_text(encoding="utf-8").splitlines() if cfg_path.exists() else []
    if len(args) >= 4 and args[0] == "plugin" and args[1] == "marketplace" and args[2] == "add":
        pass
    elif len(args) >= 3 and args[0] == "plugin":
        act = args[1]
        target = args[3] if (len(args) >= 4 and args[2] == "--") else args[2]
        header = f'[plugins."{{target}}"]'
        if act == "add":
            if header not in lines:
                lines.extend([header, "enabled = true", ""])
        elif act == "remove":
            out = []
            skip = False
            for ln in lines:
                if ln.strip() == header:
                    skip = True
                    continue
                if skip and ln.startswith("["):
                    skip = False
                if not skip:
                    out.append(ln)
            lines = out
        cfg_path.write_text("\\n".join(lines) + ("\\n" if lines else ""), encoding="utf-8")
'''
    for host in ("agy", "claude", "codex"):
        exe = bin_dir / host
        exe.write_text(
            script_template.format(py=sys.executable, host=host, log_path=str(log_file), fail_host=fail_host),
            encoding="utf-8",
        )
        os.chmod(exe, 0o755)


def _run_kelva_subprocess(args: list[str], *, env: dict[str, str]) -> tuple[int, str, str]:
    proc = subprocess.run(
        [sys.executable, "-B", "-m", "kelva", *args],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    return proc.returncode, proc.stdout, proc.stderr


def _run_kelva(args: list[str], *, env: dict[str, str], mock_probe: bool = True) -> tuple[int, str, str]:
    out = io.StringIO()
    err = io.StringIO()
    if mock_probe:
        with (
            mock.patch.dict(os.environ, env, clear=True),
            mock.patch("kelva.cli.common.probe_runtime_clis", return_value=_FAKE_CLI_VERSIONS),
            redirect_stdout(out),
            redirect_stderr(err),
        ):
            code = main(args)
    else:
        with mock.patch.dict(os.environ, env, clear=True), redirect_stdout(out), redirect_stderr(err):
            code = main(args)
    return code, out.getvalue(), err.getvalue()


def _build_env(home: Path, bin_dir: Path) -> dict[str, str]:
    return {
        "PATH": f"{bin_dir}:/usr/bin:/bin",
        "HOME": str(home),
        "KELVA_HOME_OVERRIDE": str(home),
        "PYTHONPATH": str(REPO_ROOT / "src"),
    }


def _snapshot_tree(root: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    for p in sorted(root.rglob("*")):
        if p.is_file():
            out[p.relative_to(root).as_posix()] = p.read_text(encoding="utf-8", errors="replace")
    return out


class PluginManagerIntegrationTests(unittest.TestCase):
    def test_install_success_text_shows_only_outstanding_steps(self) -> None:
        for missing in ({"arch-harness", "role-hub"}, {"role-hub"}, set()):
            with self.subTest(missing=missing), tempfile.TemporaryDirectory() as tmp:
                home = Path(tmp)
                env = _build_env(home, home / "bin")
                args = ["install", "--plugins", "arch-harness,role-hub", "--hosts", "codex",
                        "--source-root", tmp, "--strategy", "A", "--yes"]
                versions = {key: None if key in missing else "present" for key in ("arch-harness", "role-hub")}
                with mock.patch.dict(_FAKE_CLI_VERSIONS, versions):
                    code, out, err = _run_kelva([*args, "--json"], env=env)
                    self.assertEqual(code, EXIT_OK, err)
                    receipt = json.loads(out)
                    self.assertEqual(receipt["schema"], "kelva.tx_manifest/v1")
                    plugin = receipt["pluginOrchestration"]
                    code, text, err = _run_kelva(args, env=env)
                    self.assertEqual(code, EXIT_OK, err)
                    self.assertIn("事务已提交", text)
                    for step in plugin["manualCliSteps"]:
                        self.assertEqual(text.count(step["command"]), int(step["componentId"] in missing))
                    self.assertIn("codex:cli_missing", text)
                    for note in plugin["postInstallNotes"]:
                        self.assertEqual(text.count(note), 1)
                    code, rules, err = _run_kelva([*args, "--rules-only"], env=env)
                    self.assertEqual(code, EXIT_OK, err)
                    self.assertNotIn("pip install", rules)
                    self.assertNotIn("codex:cli_missing", rules)
                    self.assertNotIn("后续提醒", rules)

    def test_status_add_idempotent_remove_and_reconcile(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            home = base / "home"
            home.mkdir()
            source_root = base / "sources"
            commit = _init_git_repo(source_root / "delegate")
            manifest_raw = json.loads(OFFICIAL_MANIFEST_PATH.read_text(encoding="utf-8"))
            for c in manifest_raw["components"]:
                if c["id"] == "delegate":
                    c["source"]["commit"] = commit
            manifest_path = base / "kelva.json"
            manifest_path.write_text(json.dumps(manifest_raw), encoding="utf-8")

            bin_dir = base / "bin"
            log_file = base / "calls.jsonl"
            _write_fake_host_clis(bin_dir, log_file)
            env = _build_env(home, bin_dir)

            # 1. status is strictly read-only (0 bytes changed) via real subprocess entrypoint and runtime probes.
            before = _snapshot_tree(home)
            code_st, out_st, _ = _run_kelva_subprocess(
                ["status", "--home", str(home), "--manifest", str(manifest_path), "--json"], env=env
            )
            self.assertEqual(code_st, EXIT_OK, msg=out_st)
            st_data = json.loads(out_st)
            self.assertEqual(st_data["schema"], "kelva.status_report/v1")
            self.assertEqual(len(st_data["components"]), 8)
            self.assertEqual(_snapshot_tree(home), before)

            # 2. add --dry-run writes nothing and previews exact 3-host commands.
            code_dry, out_dry, _ = _run_kelva(
                ["add", "delegate", "--home", str(home), "--manifest", str(manifest_path), "--source-root", str(source_root), "--dry-run", "--json"],
                env=env,
            )
            self.assertEqual(code_dry, EXIT_OK, msg=out_dry)
            dry_data = json.loads(out_dry)
            self.assertEqual(dry_data["schema"], "kelva.manage_plan/v1")
            self.assertEqual(len(dry_data["pluginOps"]), 3)
            self.assertEqual(_snapshot_tree(home), before)

            # 3. add --yes fetches immutable SHA slot, invokes all 3 CLIs, writes ownership.json and reconciles managed block.
            with mock.patch("kelva.cli.common.probe_runtime_clis", return_value=_FAKE_CLI_VERSIONS) as probe_mock:
                code_add, out_add, _ = _run_kelva(
                    ["add", "delegate", "--home", str(home), "--manifest", str(manifest_path), "--source-root", str(source_root), "--yes", "--json"],
                    env=env,
                    mock_probe=False,
                )
            self.assertEqual(probe_mock.call_count, 1)
            self.assertEqual(code_add, EXIT_OK, msg=out_add)
            add_data = json.loads(out_add)
            self.assertEqual(add_data["schema"], "kelva.manage_result/v1")
            self.assertEqual(len(add_data["pluginOps"]), 3)
            self.assertTrue((home / ".kelva" / "sources" / "delegate" / commit).is_dir())
            ledger_path = home / ".kelva" / "ownership.json"
            self.assertTrue(ledger_path.is_file())
            self.assertEqual(stat.S_IMODE(ledger_path.stat().st_mode), 0o600)
            claude_md = (home / ".claude" / "CLAUDE.md").read_text(encoding="utf-8")
            self.assertIn("delegate", claude_md)
            self.assertNotIn("spec-guard", claude_md)

            calls = [json.loads(line) for line in log_file.read_text(encoding="utf-8").splitlines()]
            self.assertTrue(any(c["host"] == "codex" and c["args"][1] == "add" for c in calls))

            # 4. Re-running add is strictly idempotent (0 new pluginOps).
            call_count_before = len(calls)
            code_idem, out_idem, _ = _run_kelva(
                ["add", "delegate", "--home", str(home), "--manifest", str(manifest_path), "--source-root", str(source_root), "--yes", "--json"],
                env=env,
            )
            self.assertEqual(code_idem, EXIT_OK, msg=out_idem)
            self.assertEqual(len(json.loads(out_idem)["pluginOps"]), 0)
            calls_after = [json.loads(line) for line in log_file.read_text(encoding="utf-8").splitlines()]
            self.assertEqual(len(calls_after), call_count_before)

            # 5. remove --yes uninstalls via 3 host CLIs and auto-reconciles rule block to fallback.
            code_rm, out_rm, _ = _run_kelva(
                ["remove", "delegate", "--home", str(home), "--manifest", str(manifest_path), "--yes", "--json"],
                env=env,
            )
            self.assertEqual(code_rm, EXIT_OK, msg=out_rm)
            rm_data = json.loads(out_rm)
            self.assertEqual(len(rm_data["pluginOps"]), 3)
            claude_md_after = (home / ".claude" / "CLAUDE.md").read_text(encoding="utf-8")
            self.assertNotIn("`delegate`", claude_md_after)
            calls_rm = [json.loads(line) for line in log_file.read_text(encoding="utf-8").splitlines()]
            self.assertTrue(any(c["host"] == "codex" and c["args"][1] == "remove" for c in calls_rm))

    def test_source_cache_security_and_codex_disable_honesty(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            home = base / "home"
            home.mkdir()
            source_root = base / "sources"
            commit = _init_git_repo(source_root / "delegate")
            manifest_raw = copy.deepcopy(json.loads(OFFICIAL_MANIFEST_PATH.read_text(encoding="utf-8")))
            for c in manifest_raw["components"]:
                if c["id"] == "delegate":
                    c["source"]["commit"] = commit
            manifest = parse_manifest(manifest_raw)
            comp = manifest.component_map()["delegate"]

            roots = resolve_roots(home_arg=str(home), env={})
            # Isolated mode without --source-root never touches the network.
            skipped = ensure_source_slot(roots, comp, hosts=("agy",), source_root=None)
            self.assertEqual(skipped.status, "SKIPPED")
            self.assertEqual(skipped.detail, "isolated_requires_source_root")

            # Fetch clean slot, then test reuse, dirty tree, symlink escape, and SHA mismatch.
            res = ensure_source_slot(roots, comp, hosts=("agy",), source_root=source_root)
            self.assertEqual(res.status, "PASS")
            assert res.slot_dir is not None
            reused = ensure_source_slot(roots, comp, hosts=("agy",), source_root=source_root)
            self.assertTrue(reused.reused)

            # Dirty working tree fails closed.
            dirty_file = res.slot_dir / "dirty.txt"
            dirty_file.write_text("tamper", encoding="utf-8")
            with self.assertRaises(KelvaError) as ctx_dirty:
                verify_source_slot(res.slot_dir, commit, required_subdirs=("plugins/delegate",))
            self.assertEqual(ctx_dirty.exception.code, "SRC_DIRTY_TREE")
            dirty_file.unlink()

            # Escaping symlink fails closed.
            esc = res.slot_dir / "escape_link"
            esc.symlink_to("/etc/passwd")
            with self.assertRaises(KelvaError) as ctx_sym:
                verify_source_slot(res.slot_dir, commit, required_subdirs=("plugins/delegate",))
            self.assertEqual(ctx_sym.exception.code, "FS_SYMLINK_ESCAPE")
            esc.unlink()

            # SHA mismatch fails closed.
            wrong_sha = "1" * 40
            with self.assertRaises(KelvaError) as ctx_sha:
                verify_source_slot(res.slot_dir, wrong_sha, required_subdirs=("plugins/delegate",))
            self.assertEqual(ctx_sha.exception.code, "SRC_SHA_MISMATCH")

            # Codex disable returns honest SKIPPED instead of invoking `codex plugin disable`.
            codex_res = run_host_plugin_action("codex", "disable", "delegate@delegate-marketplace", isolated_roots=roots)
            self.assertEqual(codex_res.status, "SKIPPED")
            self.assertEqual(codex_res.detail, "unsupported_disable_on_codex")
            self.assertIn("codex plugin remove", codex_res.manual_command or "")

    def test_partial_failure_stops_without_deleting_marketplace(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            home = base / "home"
            home.mkdir()
            source_root = base / "sources"
            commit = _init_git_repo(source_root / "delegate")
            manifest_raw = json.loads(OFFICIAL_MANIFEST_PATH.read_text(encoding="utf-8"))
            for c in manifest_raw["components"]:
                if c["id"] == "delegate":
                    c["source"]["commit"] = commit
            manifest_path = base / "kelva.json"
            manifest_path.write_text(json.dumps(manifest_raw), encoding="utf-8")

            bin_dir = base / "bin"
            log_file = base / "calls.jsonl"
            _write_fake_host_clis(bin_dir, log_file, fail_host="claude")
            env = _build_env(home, bin_dir)

            code, out, stderr = _run_kelva(
                ["add", "delegate", "--home", str(home), "--manifest", str(manifest_path), "--source-root", str(source_root), "--yes", "--json"],
                env=env,
            )
            self.assertEqual(code, EXIT_CONFLICT_OR_FAIL, msg=out)
            payload = json.loads(out)
            self.assertEqual(payload["errorCode"], "HOST_CLI_FAILED")
            self.assertEqual([op["host"] for op in payload["pluginOps"]], ["agy", "claude"])
            self.assertEqual(payload["pluginOps"][0]["status"], "PASS")
            self.assertEqual(payload["pluginOps"][1]["status"], "FAIL")
            self.assertFalse((home / ".claude" / "CLAUDE.md").exists())
            self.assertIn("claude plugin uninstall", stderr)

            calls = [json.loads(line) for line in log_file.read_text(encoding="utf-8").splitlines()]
            self.assertFalse(any("remove" in c["args"] for c in calls))

    def test_install_command_with_source_root_orchestrates_plugins(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            home = base / "home"
            home.mkdir()
            source_root = base / "sources"
            commit = _init_git_repo(source_root / "delegate")
            manifest_raw = json.loads(OFFICIAL_MANIFEST_PATH.read_text(encoding="utf-8"))
            for c in manifest_raw["components"]:
                if c["id"] == "delegate":
                    c["source"]["commit"] = commit
            manifest_path = base / "kelva.json"
            manifest_path.write_text(json.dumps(manifest_raw), encoding="utf-8")

            bin_dir = base / "bin"
            log_file = base / "calls.jsonl"
            _write_fake_host_clis(bin_dir, log_file)
            env = _build_env(home, bin_dir)

            code, out, _ = _run_kelva(
                [
                    "install",
                    "--home", str(home),
                    "--manifest", str(manifest_path),
                    "--plugins", "delegate",
                    "--hosts", "claude",
                    "--source-root", str(source_root),
                    "--dry-run",
                    "--json",
                ],
                env=env,
            )
            self.assertEqual(code, EXIT_OK, msg=out)
            dry = json.loads(out)
            self.assertEqual(dry["schema"], "kelva.tx_plan/v1")
            self.assertIn("pluginOrchestrationPlan", dry)

            # Pre-existing compatible `kb` on claude must NOT leak into explicit `--plugins delegate` install.
            (home / ".claude").mkdir(parents=True, exist_ok=True)
            (home / ".claude/settings.json").write_text(
                json.dumps({"enabledPlugins": {"kb@kb-marketplace": True}}), encoding="utf-8"
            )
            # Corrupt CLAUDE_CONFIG_DIR in env must never escape isolated home.
            env_with_override = dict(env)
            env_with_override["CLAUDE_CONFIG_DIR"] = str(base / "wrong-claude")
            code_ok, out_ok, _ = _run_kelva(
                [
                    "install",
                    "--home", str(home),
                    "--manifest", str(manifest_path),
                    "--plugins", "delegate",
                    "--hosts", "claude",
                    "--source-root", str(source_root),
                    "--yes",
                    "--json",
                ],
                env=env_with_override,
            )
            self.assertEqual(code_ok, EXIT_OK, msg=out_ok)
            data = json.loads(out_ok)
            self.assertEqual(data["schema"], "kelva.tx_manifest/v1")
            self.assertIn("pluginOrchestration", data)
            self.assertEqual(len(data["pluginOrchestration"]["pluginOps"]), 1)
            self.assertFalse((base / "wrong-claude").exists())
            # Only claude actually installed delegate; unselected kb and agy/codex delegate must not appear.
            claude_md_text = (home / ".claude/CLAUDE.md").read_text(encoding="utf-8")
            self.assertIn("`delegate`", claude_md_text)
            self.assertNotIn("`kb`", claude_md_text)
            self.assertNotIn("`delegate`", (home / ".gemini/GEMINI.md").read_text(encoding="utf-8"))

    def test_ignored_file_mismatch_marketplace_corrupt_ledger_and_claude_enable_selector(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            home = base / "home"
            home.mkdir()
            source_root = base / "sources"
            commit = _init_git_repo(source_root / "delegate")
            # Add .gitignore to test ignored-file detection in source slot.
            gi = source_root / "delegate" / ".gitignore"
            gi.write_text("*.ignored\n", encoding="utf-8")
            git = shutil.which("git") or "git"
            subprocess.run([git, "add", ".gitignore"], cwd=source_root / "delegate", check=True)
            subprocess.run([git, "commit", "-m", "add gitignore"], cwd=source_root / "delegate", check=True, stdout=subprocess.DEVNULL)
            commit = subprocess.run([git, "rev-parse", "HEAD"], cwd=source_root / "delegate", check=True, capture_output=True, text=True).stdout.strip()

            manifest_raw = json.loads(OFFICIAL_MANIFEST_PATH.read_text(encoding="utf-8"))
            for c in manifest_raw["components"]:
                if c["id"] == "delegate":
                    c["source"]["commit"] = commit
            manifest_path = base / "kelva.json"
            manifest_path.write_text(json.dumps(manifest_raw), encoding="utf-8")
            manifest = parse_manifest(manifest_raw)
            comp = manifest.component_map()["delegate"]
            roots = resolve_roots(home_arg=str(home), env={})
            slot = ensure_source_slot(roots, comp, hosts=("claude",), source_root=source_root).slot_dir
            assert slot is not None
            ignored_file = slot / "sneaky.ignored"
            ignored_file.write_text("extra", encoding="utf-8")
            with self.assertRaises(KelvaError) as ctx_ign:
                verify_source_slot(slot, commit, required_subdirs=(".",))
            self.assertEqual(ctx_ign.exception.code, "SRC_DIRTY_TREE")
            ignored_file.unlink()

            bin_dir = base / "bin"
            log_file = base / "calls.jsonl"
            _write_fake_host_clis(bin_dir, log_file)
            env = _build_env(home, bin_dir)

            # Corrupted ownership ledger must fail before mutating hosts and stay untouched.
            ledger_path = home / ".kelva" / "ownership.json"
            ledger_path.parent.mkdir(parents=True, exist_ok=True)
            ledger_path.write_text("{broken-json", encoding="utf-8")
            code_bad, out_bad, _ = _run_kelva(
                ["add", "delegate", "--home", str(home), "--hosts", "claude", "--manifest", str(manifest_path), "--source-root", str(source_root), "--yes", "--json"],
                env=env,
            )
            self.assertNotEqual(code_bad, EXIT_OK, msg=out_bad)
            self.assertEqual(ledger_path.read_text(encoding="utf-8"), "{broken-json")
            ledger_path.unlink()

            # Pre-existing marketplace pointing to a wrong source path must be rejected.
            mkt_flag = home / ".claude" / ".mkt_added"
            mkt_flag.parent.mkdir(parents=True, exist_ok=True)
            mkt_flag.write_text(str(base / "other-source"), encoding="utf-8")
            code_mm, out_mm, _ = _run_kelva(
                ["add", "delegate", "--home", str(home), "--hosts", "claude", "--manifest", str(manifest_path), "--source-root", str(source_root), "--yes", "--json"],
                env=env,
            )
            self.assertEqual(code_mm, EXIT_CONFLICT_OR_FAIL, msg=out_mm)
            self.assertEqual(json.loads(out_mm)["pluginOps"][0]["detail"], "marketplace_source_mismatch")

            # Re-enabling a disabled Claude plugin must pass full `name@marketplace` selector.
            mkt_flag.unlink()
            (home / ".claude" / "settings.json").write_text(
                json.dumps({"enabledPlugins": {"delegate@delegate-marketplace": False}}), encoding="utf-8"
            )
            code_en, out_en, _ = _run_kelva(
                ["add", "delegate", "--home", str(home), "--hosts", "claude", "--manifest", str(manifest_path), "--source-root", str(source_root), "--yes", "--json"],
                env=env,
            )
            self.assertEqual(code_en, EXIT_OK, msg=out_en)
            calls = [json.loads(line) for line in log_file.read_text(encoding="utf-8").splitlines()]
            self.assertTrue(
                any(c["host"] == "claude" and c["args"][:2] == ["plugin", "enable"] and "delegate@delegate-marketplace" in c["args"] for c in calls)
            )
