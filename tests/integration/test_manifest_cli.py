"""Integration tests for `kelva manifest` CLI commands."""

from __future__ import annotations

import copy
import io
import json
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

from kelva import __version__
from kelva.cli.main import main
from kelva.core.models import EXIT_BLOCK_OR_PROTOCOL, EXIT_OK

OFFICIAL_MANIFEST_PATH = Path(__file__).resolve().parent.parent.parent / "manifests" / "kelva.json"


def _run_cli(args: list[str]) -> tuple[int, str, str]:
    out = io.StringIO()
    err = io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        code = main(args)
    return code, out.getvalue(), err.getvalue()


class ManifestCliTests(unittest.TestCase):
    def test_validate_official_manifest(self) -> None:
        code, stdout, stderr = _run_cli(["manifest", "validate", "--json"])
        self.assertEqual(code, EXIT_OK, msg=stderr)
        payload = json.loads(stdout)
        self.assertEqual(payload["schema"], "kelva.manifest_result/v1")
        self.assertTrue(payload["valid"])

    def test_validate_rejects_unpinned_and_missing_manifest(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bad_path = Path(tmp) / "bad.json"
            raw = json.loads(OFFICIAL_MANIFEST_PATH.read_text(encoding="utf-8"))
            raw = copy.deepcopy(raw)
            raw["components"][0]["source"]["commit"] = "main"
            bad_path.write_text(json.dumps(raw), encoding="utf-8")

            code, stdout, _ = _run_cli(["manifest", "validate", "--manifest", str(bad_path), "--json"])
            self.assertEqual(code, EXIT_BLOCK_OR_PROTOCOL)
            self.assertEqual(json.loads(stdout)["errorCode"], "MF_UNPINNED_SOURCE")

            missing = Path(tmp) / "missing.json"
            code_m, stdout_m, _ = _run_cli(["manifest", "validate", "--manifest", str(missing), "--json"])
            self.assertEqual(code_m, EXIT_BLOCK_OR_PROTOCOL)
            self.assertEqual(json.loads(stdout_m)["errorCode"], "MF_SCHEMA_INVALID")

    def test_render_with_degraded_and_fallbacks(self) -> None:
        code, stdout, _ = _run_cli(
            [
                "manifest",
                "render",
                "--plugins",
                "arch-harness,delegate",
                "--degraded",
                "delegate",
                "--fallbacks",
                "code-review-and-quality",
                "--host",
                "claude",
                "--json",
            ]
        )
        self.assertEqual(code, EXIT_OK)
        payload = json.loads(stdout)
        block = payload["managedBlock"]
        self.assertLessEqual(block["lineCount"], 30)
        self.assertNotIn("delegate", block["text"])
        self.assertIn("code-review-and-quality", block["text"])

    def test_manifest_store_prefers_bundled_wheel_and_falls_back_to_repo(self) -> None:
        from kelva.adapters.manifest_store import default_manifest_path, load_manifest

        official_text = OFFICIAL_MANIFEST_PATH.read_text(encoding="utf-8")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)

            # Simulated non-editable wheel install (no repo-root manifests/kelva.json).
            fake_wheel_adapter = root / "site-packages" / "kelva" / "adapters" / "manifest_store.py"
            fake_wheel_adapter.parent.mkdir(parents=True)
            bundled_manifest = root / "site-packages" / "kelva" / "_bundled_manifests" / "kelva.json"
            bundled_manifest.parent.mkdir(parents=True)
            bundled_manifest.write_text(official_text, encoding="utf-8")

            resolved_wheel = default_manifest_path(anchor=fake_wheel_adapter)
            self.assertEqual(resolved_wheel, bundled_manifest.resolve())
            loaded = load_manifest(None, anchor=fake_wheel_adapter)
            self.assertEqual(loaded.kit_version, __version__)

            # Simulated source checkout (no _bundled_manifests directory).
            fake_repo_adapter = root / "repo" / "src" / "kelva" / "adapters" / "manifest_store.py"
            fake_repo_adapter.parent.mkdir(parents=True)
            repo_manifest = root / "repo" / "manifests" / "kelva.json"
            repo_manifest.parent.mkdir(parents=True)
            repo_manifest.write_text(official_text, encoding="utf-8")

            resolved_repo = default_manifest_path(anchor=fake_repo_adapter)
            self.assertEqual(resolved_repo, repo_manifest.resolve())

    def test_pyproject_bundles_official_manifest(self) -> None:
        pyproject_text = (OFFICIAL_MANIFEST_PATH.parent.parent / "pyproject.toml").read_text(encoding="utf-8")
        self.assertIn('"kelva._bundled_manifests"', pyproject_text)
        self.assertIn('"kelva._bundled_manifests" = "manifests"', pyproject_text)
        self.assertIn("[tool.setuptools.package-data]", pyproject_text)
        self.assertIn('"kelva.json"', pyproject_text)


if __name__ == "__main__":
    unittest.main()
