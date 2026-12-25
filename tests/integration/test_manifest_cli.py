"""Integration tests for `kelva manifest` CLI commands."""

from __future__ import annotations

import copy
import io
import json
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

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


if __name__ == "__main__":
    unittest.main()
