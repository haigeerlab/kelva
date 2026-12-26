"""Integration tests for `kelva setup`, `kelva upgrade`, and Kelva-owned marketplace replacement."""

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
from unittest import mock

from kelva.adapters.fs_safe import resolve_roots
from kelva.adapters.host_cli import run_host_plugin_install
from kelva.adapters.host_marketplace import is_strict_kelva_slot_path
from kelva.adapters.ownership_store import save_ownership_records
from kelva.cli.main import main
from kelva.cli.plugin_exec import execute_plugin_ops
from kelva.cli.setup_upgrade import cmd_setup
from kelva.core.manage_models import HostPluginOp, OwnershipRecord
from kelva.core.manifest import parse_manifest
from kelva.core.models import EXIT_ABORTED_OR_TAMPERED, EXIT_BLOCK_OR_PROTOCOL, EXIT_CONFLICT_OR_FAIL, EXIT_OK

_FAKE_CLI_VERSIONS = {
    "git": "git version 2.40.0",
    "gh": "gh version 2.40.0",
    "ruff": "ruff 0.5.0",
    "node": "v20.0.0",
    "arch-harness": "present",
    "role-hub": None,
    "claude": "1.0.0",
    "codex": "1.0.0",
}


def _init_git_repo(repo_dir: Path, files: dict[str, str]) -> str:
    repo_dir.mkdir(parents=True, exist_ok=True)
    for rel, content in files.items():
        fpath = repo_dir / rel
        fpath.parent.mkdir(parents=True, exist_ok=True)
        fpath.write_text(content, encoding="utf-8")
    env = {
        **os.environ,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_AUTHOR_NAME": "Test",
        "GIT_AUTHOR_EMAIL": "test@example.com",
        "GIT_COMMITTER_NAME": "Test",
        "GIT_COMMITTER_EMAIL": "test@example.com",
    }
    subprocess.run(["git", "-C", str(repo_dir), "init", "-b", "main"], check=True, env=env, capture_output=True)
    subprocess.run(["git", "-C", str(repo_dir), "add", "."], check=True, env=env, capture_output=True)
    subprocess.run(["git", "-C", str(repo_dir), "commit", "-m", "init"], check=True, env=env, capture_output=True)
    res = subprocess.run(["git", "-C", str(repo_dir), "rev-parse", "HEAD"], check=True, env=env, capture_output=True, text=True)
    return res.stdout.strip()


def _write_fake_host_cli(bin_dir: Path, host: str, state_dir: Path) -> None:
    script = bin_dir / host
    body = f"""#!{sys.executable}
import json, os, sys
from pathlib import Path

HOST = {host!r}
STATE = Path({str(state_dir)!r}) / f"{{HOST}}.json"
LOG = Path({str(state_dir)!r}) / f"{{HOST}}.log"
FAIL_FLAG = Path({str(state_dir)!r}) / f"{{HOST}}.fail"

args = sys.argv[1:]
if args == ["--version"]:
    print(f"{{HOST}} 1.0.0")
    raise SystemExit(0)

LOG.parent.mkdir(parents=True, exist_ok=True)
with LOG.open("a", encoding="utf-8") as fh:
    fh.write(json.dumps(args) + "\\n")

state = json.loads(STATE.read_text(encoding="utf-8")) if STATE.exists() else {{"mkts": {{}}, "plugins": {{}}}}
fail_mode = FAIL_FLAG.read_text(encoding="utf-8").strip() if FAIL_FLAG.exists() else ""

if args[:3] == ["plugin", "marketplace", "list"]:
    print(json.dumps({{"marketplaces": [{{"name": k, "path": v}} for k, v in state["mkts"].items()]}}))
    raise SystemExit(0)

if args[:3] == ["plugin", "marketplace", "add"]:
    src = args[3]
    if fail_mode == "mkt_replace_add" and state["mkts"].get("kb-marketplace") is None and "removed" in state:
        print("network or path error", file=sys.stderr)
        raise SystemExit(1)
    if "kb-marketplace" in state["mkts"] and state["mkts"]["kb-marketplace"] != src:
        print("Error: marketplace kb-marketplace already exists", file=sys.stderr)
        raise SystemExit(1)
    mkt_name = "kb-marketplace" if "kb" in src else "delegate-marketplace"
    state["mkts"][mkt_name] = src
    STATE.write_text(json.dumps(state), encoding="utf-8")
    raise SystemExit(0)

if args[:3] == ["plugin", "marketplace", "remove"]:
    name = args[-1]
    state["mkts"].pop(name, None)
    state["removed"] = True
    STATE.write_text(json.dumps(state), encoding="utf-8")
    raise SystemExit(0)

if args[:2] == ["plugin", "install"] or args[:2] == ["plugin", "add"]:
    if fail_mode == "install_delegate" and "delegate" in " ".join(args):
        print("simulated install failure", file=sys.stderr)
        raise SystemExit(1)
    target = args[-1]
    home = Path(os.environ["HOME"])
    if HOST == "agy":
        name = Path(target).name
        cfg = home / ".gemini/config/config.json"
        cfg.parent.mkdir(parents=True, exist_ok=True)
        data = json.loads(cfg.read_text(encoding="utf-8")) if cfg.exists() else {{"plugins": {{}}}}
        data.setdefault("plugins", {{}})[name] = {{"enabled": True}}
        cfg.write_text(json.dumps(data), encoding="utf-8")
    elif HOST == "claude":
        cfg = home / ".claude/settings.json"
        cfg.parent.mkdir(parents=True, exist_ok=True)
        data = json.loads(cfg.read_text(encoding="utf-8")) if cfg.exists() else {{"enabledPlugins": {{}}}}
        data.setdefault("enabledPlugins", {{}})[target] = True
        cfg.write_text(json.dumps(data), encoding="utf-8")
    raise SystemExit(0)

if args[:2] == ["plugin", "uninstall"] or args[:2] == ["plugin", "remove"]:
    target = args[-1]
    home = Path(os.environ["HOME"])
    if HOST == "agy":
        cfg = home / ".gemini/config/config.json"
        if cfg.exists():
            data = json.loads(cfg.read_text(encoding="utf-8"))
            data.get("plugins", {{}}).pop(target, None)
            cfg.write_text(json.dumps(data), encoding="utf-8")
    elif HOST == "claude":
        cfg = home / ".claude/settings.json"
        if cfg.exists():
            data = json.loads(cfg.read_text(encoding="utf-8"))
            data.get("enabledPlugins", {{}}).pop(target, None)
            cfg.write_text(json.dumps(data), encoding="utf-8")
    raise SystemExit(0)

raise SystemExit(0)
"""
    script.write_text(body, encoding="utf-8")
    script.chmod(stat.S_IRWXU)


def _run_main(args: list[str], bin_dir: Path) -> tuple[int, str, str]:
    out = io.StringIO()
    err = io.StringIO()
    env = {
        k: v
        for k, v in os.environ.items()
        if k not in ("KELVA_HOME_OVERRIDE", "KELVA_STATE_DIR", "XDG_CONFIG_HOME", "CODEX_HOME", "CLAUDE_CONFIG_DIR")
    }
    env["PATH"] = f"{bin_dir}:{os.environ.get('PATH', '')}"
    with (
        mock.patch.dict(os.environ, env, clear=True),
        mock.patch("kelva.cli.common.probe_runtime_clis", return_value=_FAKE_CLI_VERSIONS),
        redirect_stdout(out),
        redirect_stderr(err),
    ):
        code = main(args)
    return code, out.getvalue(), err.getvalue()


def _write_manifest(path: Path, kb_sha: str, del_sha: str) -> None:
    payload = {
        "schemaVersion": 1,
        "kitVersion": "1.2.0",
        "profiles": {"lite": ["kb"], "standard": ["kb", "delegate"]},
        "components": [
            {
                "id": "kb",
                "kind": "plugin",
                "source": {"repo": "haigeerlab/kb-plugin", "commit": kb_sha, "tag": "v0.7.0"},
                "contract": {"type": "semver_range", "minVersion": "0.1.0", "maxExclusive": "2.0.0"},
                "hosts": ["agy", "claude", "codex"],
                "dependsOn": [],
                "summary": "KB",
                "install": {
                    "driver": "host_plugin",
                    "marketplaceName": "kb-marketplace",
                    "pluginName": "kb",
                    "agySubdir": "plugins/kb",
                    "claudeSubdir": ".",
                    "codexSubdir": ".",
                },
            },
            {
                "id": "delegate",
                "kind": "plugin",
                "source": {"repo": "haigeerlab/delegate-plugin", "commit": del_sha, "tag": "v0.25.0"},
                "contract": {"type": "semver_range", "minVersion": "0.1.0", "maxExclusive": "2.0.0"},
                "hosts": ["agy", "claude", "codex"],
                "dependsOn": [],
                "summary": "Delegate",
                "install": {
                    "driver": "host_plugin",
                    "marketplaceName": "delegate-marketplace",
                    "pluginName": "delegate",
                    "agySubdir": "plugins/delegate",
                    "claudeSubdir": ".",
                    "codexSubdir": ".",
                },
            },
        ],
        "retiredBlacklist": [],
    }
    path.write_text(json.dumps(payload, indent=2), encoding="utf-8")


class SetupUpgradeCliTests(unittest.TestCase):
    def test_strict_kelva_slot_path_validation(self) -> None:
        with tempfile.TemporaryDirectory() as home_tmp:
            roots = resolve_roots(home_arg=home_tmp, env={})
            sha = "a" * 40
            valid = roots.home / ".kelva" / "sources" / "kb" / sha
            valid.mkdir(parents=True)
            self.assertEqual(is_strict_kelva_slot_path(roots, "kb", str(valid)), valid.resolve())
            self.assertIsNone(is_strict_kelva_slot_path(None, "kb", str(valid)))
            self.assertIsNone(is_strict_kelva_slot_path(roots, "kb", "https://example.com/kb"))
            self.assertIsNone(is_strict_kelva_slot_path(roots, "kb", "relative/path"))
            self.assertIsNone(is_strict_kelva_slot_path(roots, "kb", str(valid.parent)))
            bad_name = roots.home / ".kelva" / "sources" / "kb" / "not-a-sha"
            bad_name.mkdir(parents=True)
            self.assertIsNone(is_strict_kelva_slot_path(roots, "kb", str(bad_name)))
            sym = roots.home / ".kelva" / "sources" / "kb" / ("b" * 40)
            sym.symlink_to(valid)
            self.assertIsNone(is_strict_kelva_slot_path(roots, "kb", str(sym)))
            self.assertIsNone(is_strict_kelva_slot_path(roots, "kb", f"{valid}\n"))
            self.assertIsNone(is_strict_kelva_slot_path(roots, "kb", f" {valid}"))

    def test_marketplace_replace_and_user_marketplace_guard_and_restore_cmd(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "home"
            bin_dir = root / "bin"
            state_dir = root / "state"
            bin_dir.mkdir()
            state_dir.mkdir()
            _write_fake_host_cli(bin_dir, "claude", state_dir)

            roots = resolve_roots(home_arg=str(home), env={})
            old_sha = "1" * 40
            new_sha = "2" * 40
            old_slot = roots.home / ".kelva" / "sources" / "kb" / old_sha
            new_slot = roots.home / ".kelva" / "sources" / "kb" / new_sha
            old_slot.mkdir(parents=True)
            new_slot.mkdir(parents=True)

            manifest = parse_manifest(
                {
                    "schemaVersion": 1,
                    "kitVersion": "1.2.0",
                    "profiles": {"lite": ["kb"]},
                    "components": [
                        {
                            "id": "kb", "kind": "plugin",
                            "source": {"repo": "haigeerlab/kb-plugin", "commit": new_sha, "tag": "v0.7.0"},
                            "contract": {"type": "semver_range", "minVersion": "0.1.0", "maxExclusive": "2.0.0"},
                            "hosts": ["claude"], "dependsOn": [],
                            "install": {"driver": "host_plugin", "marketplaceName": "kb-marketplace", "pluginName": "kb"},
                        }
                    ],
                    "retiredBlacklist": [],
                }
            )
            comp = manifest.components[0]

            old_mkt_rec = OwnershipRecord(
                "claude", "marketplace", "kb-marketplace", "kb", True, old_sha,
                source_slot=str(old_slot), status="PASS", detail="added",
            )
            wrong_mkt_rec = OwnershipRecord(
                "claude", "marketplace", "kb-marketplace", "kb", True, "3" * 40,
                source_slot=str(roots.home / ".kelva" / "sources" / "kb" / ("3" * 40)), status="PASS", detail="added",
            )

            # 1) User external marketplace -> FAIL CLOSED, never remove
            (state_dir / "claude.json").write_text(json.dumps({"mkts": {"kb-marketplace": "/tmp/user-owned-kb"}, "plugins": {}}), encoding="utf-8")
            with mock.patch.dict(os.environ, {"PATH": str(bin_dir)}):
                res_user = run_host_plugin_install(
                    "claude", comp, new_slot, isolated_roots=roots, replace_existing=True, expected_marketplace_record=old_mkt_rec
                )
            self.assertEqual(res_user.status, "FAIL")
            self.assertEqual(res_user.detail, "user_marketplace_source_mismatch")
            log_text = (state_dir / "claude.log").read_text(encoding="utf-8")
            self.assertNotIn('"remove"', log_text)

            # 1b) Different Kelva slot not matching ownership record -> FAIL CLOSED, never remove
            (state_dir / "claude.json").write_text(json.dumps({"mkts": {"kb-marketplace": str(old_slot)}, "plugins": {}}), encoding="utf-8")
            with mock.patch.dict(os.environ, {"PATH": str(bin_dir)}):
                res_mismatch = run_host_plugin_install(
                    "claude", comp, new_slot, isolated_roots=roots, replace_existing=True, expected_marketplace_record=wrong_mkt_rec
                )
            self.assertEqual(res_mismatch.status, "FAIL")
            self.assertEqual(res_mismatch.detail, "user_marketplace_source_mismatch")

            # 1c) Trailing newline in marketplace path -> rejected without strip bypass
            (state_dir / "claude.json").write_text(json.dumps({"mkts": {"kb-marketplace": f"{old_slot}\n"}, "plugins": {}}), encoding="utf-8")
            with mock.patch.dict(os.environ, {"PATH": str(bin_dir)}):
                res_nl = run_host_plugin_install(
                    "claude", comp, new_slot, isolated_roots=roots, replace_existing=True, expected_marketplace_record=old_mkt_rec
                )
            self.assertEqual(res_nl.status, "FAIL")
            self.assertEqual(res_nl.detail, "user_marketplace_source_mismatch")

            # 2) Kelva old slot -> remove fails on re-add -> reports exact old slot restore command
            (state_dir / "claude.json").write_text(json.dumps({"mkts": {"kb-marketplace": str(old_slot)}, "plugins": {}}), encoding="utf-8")
            (state_dir / "claude.fail").write_text("mkt_replace_add", encoding="utf-8")
            with mock.patch.dict(os.environ, {"PATH": str(bin_dir)}):
                res_fail = run_host_plugin_install(
                    "claude", comp, new_slot, isolated_roots=roots, replace_existing=True, expected_marketplace_record=old_mkt_rec
                )
            self.assertEqual(res_fail.status, "FAIL")
            self.assertIn(str(old_slot), res_fail.manual_command or "")
            self.assertIn("marketplace add", res_fail.manual_command or "")

            # 3) Kelva old slot -> clean replace succeeds
            (state_dir / "claude.fail").unlink()
            (state_dir / "claude.json").write_text(json.dumps({"mkts": {"kb-marketplace": str(old_slot)}, "plugins": {}}), encoding="utf-8")
            with mock.patch.dict(os.environ, {"PATH": str(bin_dir)}):
                res_ok = run_host_plugin_install(
                    "claude", comp, new_slot, isolated_roots=roots, replace_existing=True, expected_marketplace_record=old_mkt_rec
                )
            self.assertEqual(res_ok.status, "PASS", res_ok.detail)
            updated_mkts = json.loads((state_dir / "claude.json").read_text(encoding="utf-8"))["mkts"]
            self.assertEqual(updated_mkts["kb-marketplace"], str(new_slot.resolve()))

    def test_upgrade_cli_end_to_end_with_adopt_and_unmanaged_marketplace(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "home"
            bin_dir = root / "bin"
            state_dir = root / "state"
            src_root = root / "src"
            bin_dir.mkdir()
            state_dir.mkdir()
            for host in ("agy", "claude", "codex"):
                _write_fake_host_cli(bin_dir, host, state_dir)

            kb_sha = _init_git_repo(src_root / "kb-plugin", {"plugins/kb/README.md": "kb v2", "README.md": "kb v2"})
            del_sha = _init_git_repo(src_root / "delegate-plugin", {"plugins/delegate/README.md": "d", "README.md": "d"})
            manifest_path = root / "kelva.json"
            _write_manifest(manifest_path, kb_sha, del_sha)

            roots = resolve_roots(home_arg=str(home), env={})
            (home / ".gemini/config").mkdir(parents=True)
            (home / ".gemini/config/config.json").write_text(json.dumps({"plugins": {"kb": {"enabled": True}, "delegate": {"enabled": True}}}), encoding="utf-8")
            (home / ".gemini/GEMINI.md").write_text("# existing rules\n", encoding="utf-8")
            (home / ".claude").mkdir(parents=True)
            (home / ".claude/settings.json").write_text(json.dumps({"enabledPlugins": {"kb@kb-marketplace": True}}), encoding="utf-8")
            (home / ".codex").mkdir(parents=True)
            (home / ".codex/config.toml").write_text('[plugins."kb@kb-marketplace"]\nenabled = true\n', encoding="utf-8")

            old_sha = "1" * 40
            old_slot = roots.home / ".kelva" / "sources" / "kb" / old_sha
            old_slot.mkdir(parents=True)
            (state_dir / "claude.json").write_text(json.dumps({"mkts": {"kb-marketplace": str(old_slot)}, "plugins": {}}), encoding="utf-8")
            # Codex has unmanaged marketplace pointing outside .kelva/sources
            (state_dir / "codex.json").write_text(json.dumps({"mkts": {"kb-marketplace": "/tmp/manual-codex-kb"}, "plugins": {}}), encoding="utf-8")
            save_ownership_records(
                roots,
                (
                    OwnershipRecord("agy", "plugin", "kb", "kb", True, old_sha, status="PASS", detail="installed"),
                    OwnershipRecord(
                        "claude", "marketplace", "kb-marketplace", "kb", True, old_sha,
                        source_slot=str(old_slot), status="PASS", detail="added",
                    ),
                    OwnershipRecord("claude", "plugin", "kb@kb-marketplace", "kb", True, old_sha, status="PASS", detail="installed"),
                ),
            )

            # Dry-run preview
            code_pre, out_pre, err_pre = _run_main(
                ["upgrade", "--manifest", str(manifest_path), "--home", str(home), "--dry-run", "--json"], bin_dir
            )
            self.assertEqual(code_pre, EXIT_OK, err_pre)
            plan = json.loads(out_pre)
            self.assertEqual(plan["schema"], "kelva.upgrade_plan/v1")
            by_key = {(i["host"], i["componentId"]): i["status"] for i in plan["items"]}
            self.assertEqual(by_key[("agy", "kb")], "upgrade")
            self.assertEqual(by_key[("agy", "delegate")], "skipped_unmanaged")
            self.assertEqual(by_key[("claude", "kb")], "upgrade")
            self.assertEqual(by_key[("codex", "kb")], "skipped_unmanaged")

            # Execute with --adopt --yes: agy kb/delegate & claude kb upgrade; codex kb routed to manual_migration_required
            code_run, out_run, err_run = _run_main(
                [
                    "upgrade", "--manifest", str(manifest_path), "--home", str(home),
                    "--source-root", str(src_root), "--adopt", "--yes", "--json",
                ],
                bin_dir,
            )
            self.assertEqual(code_run, EXIT_OK, err_run)
            res = json.loads(out_run)
            self.assertEqual(res["action"], "upgrade")
            self.assertEqual(len(res["pluginOps"]), 3)
            self.assertEqual(len(res["manualMigrations"]), 1)
            self.assertEqual(res["manualMigrations"][0]["host"], "codex")
            self.assertIn("codex plugin marketplace remove", res["manualMigrations"][0]["manualCommand"])
            # Without an existing managed block, reconcile(adopt=False) leaves GEMINI.md untouched.
            self.assertEqual((home / ".gemini/GEMINI.md").read_text(encoding="utf-8"), "# existing rules\n")
            codex_log = (state_dir / "codex.log").read_text(encoding="utf-8") if (state_dir / "codex.log").exists() else ""
            self.assertNotIn('"remove"', codex_log)

    def test_setup_cli_json_eof_apply_partial_failure_and_toctou(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "home"
            bin_dir = root / "bin"
            state_dir = root / "state"
            src_root = root / "src"
            bin_dir.mkdir()
            state_dir.mkdir()
            _write_fake_host_cli(bin_dir, "agy", state_dir)

            kb_sha = _init_git_repo(src_root / "kb-plugin", {"plugins/kb/README.md": "kb", "README.md": "kb"})
            del_sha = _init_git_repo(src_root / "delegate-plugin", {"plugins/delegate/README.md": "d", "README.md": "d"})
            manifest_path = root / "kelva.json"
            _write_manifest(manifest_path, kb_sha, del_sha)
            (home / ".gemini/config").mkdir(parents=True)
            (home / ".gemini/config/config.json").write_text(json.dumps({"plugins": {"kb": {"enabled": True}}}), encoding="utf-8")

            # 1) --json never emits TUI frames; --json --yes rejected
            code_j, out_j, _ = _run_main(
                ["setup", "--manifest", str(manifest_path), "--home", str(home), "--hosts", "agy", "--json"], bin_dir
            )
            self.assertEqual(code_j, EXIT_OK)
            self.assertEqual(json.loads(out_j)["schema"], "kelva.setup_plan/v1")

            code_jy, _, _ = _run_main(
                ["setup", "--manifest", str(manifest_path), "--home", str(home), "--hosts", "agy", "--json", "--yes"], bin_dir
            )
            self.assertEqual(code_jy, EXIT_BLOCK_OR_PROTOCOL)

            env = {k: v for k, v in os.environ.items() if k not in ("KELVA_HOME_OVERRIDE", "KELVA_STATE_DIR", "XDG_CONFIG_HOME", "CODEX_HOME")}
            env["PATH"] = f"{bin_dir}:{os.environ.get('PATH', '')}"
            ns_args = type(
                "Args", (),
                {"manifest": str(manifest_path), "home": str(home), "hosts": "agy", "source_root": str(src_root), "no_reconcile": False, "plain": True, "dry_run": False, "yes": False, "json": False},
            )()

            class _HookedInput(io.StringIO):
                def __init__(self, lines: list[str], on_y=None) -> None:
                    super().__init__()
                    self._lines = list(lines)
                    self._on_y = on_y

                def readline(self, size: int = -1) -> str:
                    nxt = self._lines.pop(0) if self._lines else ""
                    if nxt == "y\n" and self._on_y is not None:
                        self._on_y()
                    return nxt

            def _run_setup_case(lines: list[str], on_y=None) -> tuple[int, str, str]:
                ob, eb = io.StringIO(), io.StringIO()
                with (
                    mock.patch.dict(os.environ, env, clear=True),
                    mock.patch("kelva.cli.common.probe_runtime_clis", return_value=_FAKE_CLI_VERSIONS),
                    redirect_stdout(ob),
                    redirect_stderr(eb),
                ):
                    rc = cmd_setup(ns_args, stdin=_HookedInput(lines, on_y), stdout=io.StringIO())
                return rc, ob.getvalue(), eb.getvalue()

            # 2) Plain EOF cancels with zero writes
            rc_eof, _, _ = _run_setup_case([])
            self.assertEqual(rc_eof, EXIT_OK)
            self.assertFalse((home / ".gemini/GEMINI.md").exists())

            # 3) Toggle off kb (1) + on delegate (2) -> confirm 'y' -> single lock remove + add + reconcile
            rc_ok, out_ok, _ = _run_setup_case(["1,2\n", "\n", "y\n"])
            self.assertEqual(rc_ok, EXIT_OK, out_ok)
            agy_cfg = json.loads((home / ".gemini/config/config.json").read_text(encoding="utf-8"))["plugins"]
            self.assertNotIn("kb", agy_cfg)
            self.assertIn("delegate", agy_cfg)
            self.assertTrue((home / ".gemini/GEMINI.md").exists())

            # 4) Partial failure: remove kb (1) succeeds, add delegate (2) fails -> still reconciles rules
            (state_dir / "agy.fail").write_text("install_delegate", encoding="utf-8")
            (home / ".gemini/config/config.json").write_text(json.dumps({"plugins": {"kb": {"enabled": True}}}), encoding="utf-8")
            rc_part, _, _ = _run_setup_case(["1,2\n", "\n", "y\n"])
            self.assertEqual(rc_part, EXIT_CONFLICT_OR_FAIL)
            self.assertNotIn("kb", json.loads((home / ".gemini/config/config.json").read_text(encoding="utf-8"))["plugins"])
            self.assertNotIn("kb", (home / ".gemini/GEMINI.md").read_text(encoding="utf-8"))

            # 5) TOCTOU guard: tamper managed block right before confirmation completes
            agy_cfg_file = home / ".gemini/config/config.json"
            agy_cfg_file.write_text(json.dumps({"plugins": {"kb": {"enabled": True}}}), encoding="utf-8")
            gemini_md = home / ".gemini/GEMINI.md"
            rc_toctou, _, err_toctou = _run_setup_case(
                ["1\n", "\n", "y\n"],
                on_y=lambda: gemini_md.write_text('<!-- kelva:managed:begin version="1.2.0" -->\ntampered\n<!-- kelva:managed:end -->\n', encoding="utf-8"),
            )
            self.assertEqual(rc_toctou, EXIT_ABORTED_OR_TAMPERED)
            self.assertIn("MF_BLOCK_TAMPERED", err_toctou)

            # 6) Ledger TOCTOU guard: external ownership change during confirmation aborts uninstall
            roots = resolve_roots(home_arg=str(home), env={})
            gemini_md.unlink()
            save_ownership_records(roots, (OwnershipRecord("agy", "plugin", "kb", "kb", True, kb_sha, status="PASS", detail="installed"),))
            rc_ltoctou, _, err_ltoctou = _run_setup_case(
                ["1\n", "\n", "y\n"],
                on_y=lambda: save_ownership_records(roots, (OwnershipRecord("agy", "plugin", "kb", "kb", False, kb_sha, status="PASS", detail="removed"),)),
            )
            self.assertEqual(rc_ltoctou, EXIT_ABORTED_OR_TAMPERED)
            self.assertIn("所有权台账已变化", err_ltoctou)
            self.assertIn("kb", json.loads(agy_cfg_file.read_text(encoding="utf-8"))["plugins"])

            # 7) Host source TOCTOU guard: swapping plugin source while keeping ledger/enabled identical aborts uninstall
            agy_cfg_file.write_text(json.dumps({"plugins": {"kb": {"enabled": True, "source": "/old/kelva/slot"}}}), encoding="utf-8")
            rc_stoctou, _, err_stoctou = _run_setup_case(
                ["1\n", "\n", "y\n"],
                on_y=lambda: agy_cfg_file.write_text(json.dumps({"plugins": {"kb": {"enabled": True, "source": "/manual/user/fork"}}}), encoding="utf-8"),
            )
            self.assertEqual(rc_stoctou, EXIT_ABORTED_OR_TAMPERED)
            self.assertIn("宿主插件版本或配置指纹已变化", err_stoctou)
            self.assertEqual(json.loads(agy_cfg_file.read_text(encoding="utf-8"))["plugins"]["kb"]["source"], "/manual/user/fork")

    def test_missing_slot_fails_upgrade_and_agy_uninstall_failure_blocks_ledger(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "home"
            bin_dir = root / "bin"
            state_dir = root / "state"
            bin_dir.mkdir()
            state_dir.mkdir()
            agy_script = bin_dir / "agy"
            agy_script.write_text(
                f"#!{sys.executable}\nimport sys\n"
                "if sys.argv[1:3] == ['plugin', 'uninstall']: raise SystemExit(1)\n"
                "raise SystemExit(0)\n",
                encoding="utf-8",
            )
            agy_script.chmod(stat.S_IRWXU)
            roots = resolve_roots(home_arg=str(home), env={})
            sha = "4" * 40
            slot = roots.home / ".kelva" / "sources" / "kb" / sha
            slot.mkdir(parents=True)
            manifest = parse_manifest(
                {
                    "schemaVersion": 1, "kitVersion": "1.2.0", "profiles": {"lite": ["kb"]},
                    "components": [{
                        "id": "kb", "kind": "plugin",
                        "source": {"repo": "haigeerlab/kb-plugin", "commit": sha, "tag": "v0.7.0"},
                        "contract": {"type": "semver_range", "minVersion": "0.1.0", "maxExclusive": "2.0.0"},
                        "hosts": ["agy"], "dependsOn": [],
                        "install": {"driver": "host_plugin", "marketplaceName": "kb-marketplace", "pluginName": "kb"},
                    }],
                    "retiredBlacklist": [],
                }
            )
            with mock.patch.dict(os.environ, {"PATH": str(bin_dir)}):
                res_un = run_host_plugin_install("agy", manifest.components[0], slot, isolated_roots=roots, replace_existing=True)
            self.assertEqual(res_un.status, "FAIL")
            self.assertIn("upgrade_uninstall_failed", res_un.detail)
            self.assertEqual(res_un.ownership_records, ())

            slot.rmdir()
            op = HostPluginOp("kb", "agy", "install", "haigeerlab/kb-plugin", sha, "kb-marketplace", "kb", ".", (), "upgrade_sha")
            had_fail, _, op_results, _ = execute_plugin_ops(
                roots, manifest, (op,), source_root=None, fail_on_missing_slot=True
            )
            self.assertTrue(had_fail)
            self.assertEqual(op_results[0]["status"], "FAIL")
            self.assertIn("source_slot_unavailable", str(op_results[0]["detail"]))
