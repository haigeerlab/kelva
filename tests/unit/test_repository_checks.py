"""Keep the repository's full verification path single-pass and fail closed."""

import json
import unittest
from pathlib import Path


class RepositoryChecksTests(unittest.TestCase):
    def test_full_runs_required_milestone_gates_once(self) -> None:
        root = Path(__file__).resolve().parents[2]
        checks = (root / ".github/autopilot.yml").read_text(encoding="utf-8").splitlines()
        self.assertEqual(
            [line.strip() for line in checks if line.startswith("  full:")],
            ['full: "arch-harness check --stage milestone --json"'],
        )
        gates = json.loads((root / ".harness/manifest.json").read_text(encoding="utf-8"))["gates"]
        self.assertEqual(gates["lint"]["command"], "ruff check --target-version py310 src tests".split())
        self.assertEqual(gates["test"]["command"], "python3 -B -m unittest discover -s tests -t . -v".split())
        for name in ("lint", "test", "py-purity", "security"):
            with self.subTest(gate=name):
                gate = gates[name]
                self.assertEqual(gate["status"], "enabled")
                self.assertIn(gate.get("stage", "module"), ("module", "milestone"))
                self.assertTrue(gate["command"])
                self.assertEqual(sum(g.get("command") == gate["command"] for g in gates.values()), 1)
