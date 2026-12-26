"""Integration tests for CLI `--help` fallback probing and fail-closed permission handling."""

from __future__ import annotations

import io
import json
import os
import stat
import tempfile
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from kelva.adapters.fs_safe import safe_iter_children, safe_read_text, safe_resolve_under, sha256_file
from kelva.adapters.runtime_probe import probe_cli_version
from kelva.cli.main import main
from kelva.core.models import EXIT_BLOCK_OR_PROTOCOL, EXIT_OK, KelvaError


def _write_fake_cli(bin_dir: Path, name: str, body: str) -> Path:
    script = bin_dir / name
    script.write_text("#!/bin/sh\n" + body, encoding="utf-8")
    script.chmod(stat.S_IRWXU)
    return script


def _run_cli(args: list[str], *, env_override: dict[str, str] | None = None) -> tuple[int, str, str]:
    out = io.StringIO()
    err = io.StringIO()
    clean_env = {
        k: v
        for k, v in os.environ.items()
        if k not in ("KELVA_HOME_OVERRIDE", "KELVA_STATE_DIR", "XDG_CONFIG_HOME", "CODEX_HOME")
    }
    if env_override:
        clean_env.update(env_override)
    with mock.patch.dict(os.environ, clean_env, clear=True), redirect_stdout(out), redirect_stderr(err):
        code = main(args)
    return code, out.getvalue(), err.getvalue()


class RuntimeProbeFallbackTests(unittest.TestCase):
    def test_probe_cli_version_falls_back_to_help_when_version_unsupported(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bin_dir = Path(tmp)
            _write_fake_cli(
                bin_dir,
                "arch-harness",
                'if [ "$1" = "--help" ]; then echo "usage: arch-harness"; exit 0; fi\n'
                'echo "error: unrecognized argument --version" >&2\nexit 2\n',
            )
            with mock.patch.dict(os.environ, {"PATH": f"{bin_dir}:{os.environ.get('PATH', '')}"}):
                self.assertEqual(probe_cli_version("arch-harness"), "present")

    def test_probe_cli_version_prefers_version_output(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bin_dir = Path(tmp)
            _write_fake_cli(
                bin_dir,
                "demo-cli",
                'if [ "$1" = "--version" ]; then printf "demo-cli 1.2.3\\nextra\\n"; exit 0; fi\nexit 2\n',
            )
            with mock.patch.dict(os.environ, {"PATH": f"{bin_dir}:{os.environ.get('PATH', '')}"}):
                self.assertEqual(probe_cli_version("demo-cli"), "demo-cli 1.2.3")

    def test_probe_cli_version_returns_none_when_both_version_and_help_fail(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bin_dir = Path(tmp)
            _write_fake_cli(bin_dir, "broken-cli", "exit 2\n")
            with mock.patch.dict(os.environ, {"PATH": f"{bin_dir}:{os.environ.get('PATH', '')}"}):
                self.assertIsNone(probe_cli_version("broken-cli"))

    def test_probe_cli_version_does_not_fallback_after_timeout(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bin_dir = Path(tmp)
            marker = bin_dir / "help-called"
            _write_fake_cli(
                bin_dir,
                "slow-cli",
                f'if [ "$1" = "--help" ]; then echo called > "{marker}"; exit 0; fi\n'
                "sleep 2\nexit 0\n",
            )
            with mock.patch.dict(os.environ, {"PATH": f"{bin_dir}:{os.environ.get('PATH', '')}"}):
                start = time.monotonic()
                result = probe_cli_version("slow-cli", timeout_sec=0.15)
                elapsed = time.monotonic() - start
            self.assertIsNone(result)
            self.assertFalse(marker.exists())
            self.assertLess(elapsed, 1.5)

    def test_status_cli_recognizes_help_only_python_cli(self) -> None:
        with tempfile.TemporaryDirectory() as home_tmp, tempfile.TemporaryDirectory() as bin_tmp:
            bin_dir = Path(bin_tmp)
            _write_fake_cli(
                bin_dir,
                "arch-harness",
                'if [ "$1" = "--help" ]; then echo "usage: arch-harness"; exit 0; fi\nexit 2\n',
            )
            code, stdout, stderr = _run_cli(
                ["status", "--home", home_tmp, "--json"],
                env_override={"PATH": f"{bin_dir}:{os.environ.get('PATH', '')}"},
            )
            self.assertEqual(code, EXIT_OK, stderr)
            payload = json.loads(stdout)
            rows = {item["id"]: item for item in payload["components"]}
            self.assertEqual(rows["arch-harness"]["cliState"], "cli_present")
            self.assertIsNone(rows["arch-harness"]["manualInstallCommand"])

    def test_probe_cli_version_preserves_home_for_user_site_python_cli(self) -> None:
        with tempfile.TemporaryDirectory() as home_tmp, tempfile.TemporaryDirectory() as bin_tmp:
            bin_dir = Path(bin_tmp)
            _write_fake_cli(
                bin_dir,
                "arch-harness",
                f'if [ "$HOME" != "{home_tmp}" ]; then echo "ModuleNotFoundError" >&2; exit 1; fi\n'
                'if [ "$XDG_STATE_HOME" = "$HOME" ]; then exit 1; fi\n'
                'if [ "$1" = "--help" ]; then echo "usage: arch-harness"; exit 0; fi\n'
                "exit 2\n",
            )
            env_patch = {
                "HOME": home_tmp,
                "XDG_STATE_HOME": home_tmp,
                "PATH": f"{bin_dir}:{os.environ.get('PATH', '')}",
            }
            with mock.patch.dict(os.environ, env_patch):
                self.assertEqual(probe_cli_version("arch-harness"), "present")

    def test_probe_cli_version_isolates_home_by_default_for_non_python_clis(self) -> None:
        with tempfile.TemporaryDirectory() as home_tmp, tempfile.TemporaryDirectory() as bin_tmp:
            bin_dir = Path(bin_tmp)
            marker = Path(home_tmp) / "side-effect"
            for cli_name in ("gh", "git"):
                _write_fake_cli(
                    bin_dir,
                    cli_name,
                    'printf "side" > "$HOME/side-effect"\n'
                    'printf "home=%s xdg=%s\\n" "$HOME" "$XDG_STATE_HOME"\n'
                    'if [ "$1" = "--version" ]; then exit 2; fi\n'
                    "exit 0\n",
                )
            env_patch = {
                "HOME": home_tmp,
                "XDG_STATE_HOME": home_tmp,
                "PATH": f"{bin_dir}:{os.environ.get('PATH', '')}",
            }
            with mock.patch.dict(os.environ, env_patch):
                self.assertEqual(probe_cli_version("gh"), "present")
                self.assertEqual(probe_cli_version("git"), "present")
            self.assertFalse(marker.exists())


class FsSafePermissionTests(unittest.TestCase):
    def test_fs_safe_wraps_permission_error_deterministically(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            target = root / "config.json"
            target.write_text("{}", encoding="utf-8")
            subdir = root / "plugins"
            subdir.mkdir()

            with mock.patch.object(os, "lstat", side_effect=PermissionError("denied")):
                for fn in (safe_read_text, safe_iter_children, sha256_file):
                    with self.assertRaises(KelvaError) as ctx:
                        fn(root, target)
                    self.assertEqual(ctx.exception.code, "FS_PERMISSION_DENIED")
                    self.assertEqual(ctx.exception.exit_code, EXIT_BLOCK_OR_PROTOCOL)
                    self.assertNotIn(str(root), ctx.exception.message)
                    self.assertIn("config.json", ctx.exception.message)

            with mock.patch.object(os, "stat", side_effect=PermissionError("denied")):
                for fn in (safe_read_text, sha256_file):
                    with self.assertRaises(KelvaError) as ctx:
                        fn(root, target)
                    self.assertEqual(ctx.exception.code, "FS_PERMISSION_DENIED")
                    self.assertEqual(ctx.exception.exit_code, EXIT_BLOCK_OR_PROTOCOL)
                    self.assertNotIn(str(root), ctx.exception.message)

            with mock.patch.object(Path, "read_bytes", side_effect=PermissionError("denied")):
                for fn in (safe_read_text, sha256_file):
                    with self.assertRaises(KelvaError) as ctx:
                        fn(root, target)
                    self.assertEqual(ctx.exception.code, "FS_PERMISSION_DENIED")
                    self.assertEqual(ctx.exception.exit_code, EXIT_BLOCK_OR_PROTOCOL)
                    self.assertNotIn(str(root), ctx.exception.message)

            with mock.patch.object(Path, "iterdir", side_effect=PermissionError("denied")):
                with self.assertRaises(KelvaError) as ctx:
                    safe_iter_children(root, subdir)
                self.assertEqual(ctx.exception.code, "FS_PERMISSION_DENIED")
                self.assertEqual(ctx.exception.exit_code, EXIT_BLOCK_OR_PROTOCOL)
                self.assertNotIn(str(root), ctx.exception.message)

            with mock.patch.object(Path, "resolve", side_effect=PermissionError("denied")):
                with self.assertRaises(KelvaError) as ctx:
                    safe_resolve_under(root, target)
                self.assertEqual(ctx.exception.code, "FS_PERMISSION_DENIED")
                self.assertEqual(ctx.exception.exit_code, EXIT_BLOCK_OR_PROTOCOL)
                self.assertNotIn(str(root), ctx.exception.message)

    def test_status_and_doctor_handle_unreadable_host_config_without_traceback(self) -> None:
        if os.geteuid() == 0:
            self.skipTest("Permission checks do not restrict root")
        with tempfile.TemporaryDirectory() as home_tmp:
            home = Path(home_tmp)
            cfg_dir = home / ".gemini" / "config"
            cfg_dir.mkdir(parents=True)
            cfg_file = cfg_dir / "config.json"
            cfg_file.write_text("{}", encoding="utf-8")
            try:
                cfg_file.chmod(0o000)
                cfg_dir.chmod(0o000)
                for subcmd in ("status", "doctor"):
                    code, stdout, stderr = _run_cli([subcmd, "--home", home_tmp, "--json"])
                    self.assertEqual(code, EXIT_BLOCK_OR_PROTOCOL, f"{subcmd}: stderr={stderr}")
                    self.assertNotIn("Traceback", stderr)
                    payload = json.loads(stdout)
                    self.assertEqual(payload["errorCode"], "FS_PERMISSION_DENIED")
                    self.assertNotIn(home_tmp, payload["message"])
            finally:
                cfg_dir.chmod(0o700)
                cfg_file.chmod(0o600)

    def test_status_and_doctor_handle_symlink_loop_in_parent_dir(self) -> None:
        with tempfile.TemporaryDirectory() as home_tmp:
            home = Path(home_tmp)
            gemini_dir = home / ".gemini"
            gemini_dir.mkdir(parents=True)
            loop_dir = gemini_dir / "config"
            loop_dir.symlink_to(loop_dir)
            for subcmd in ("status", "doctor"):
                code, stdout, stderr = _run_cli([subcmd, "--home", home_tmp, "--json"])
                self.assertEqual(code, EXIT_BLOCK_OR_PROTOCOL, f"{subcmd}: stderr={stderr}")
                self.assertNotIn("Traceback", stderr)
                payload = json.loads(stdout)
                self.assertEqual(payload["errorCode"], "FS_SYMLINK_ESCAPE")
