"""Unit tests for kelva.core.contracts."""

from __future__ import annotations

import json
import unittest
from pathlib import Path

from kelva.core.contracts import (
    check_component_contract,
    extract_interface_version,
    extract_plugin_version,
    extract_pyproject_version,
    parse_interface_version,
    parse_semver,
)
from kelva.core.manifest import parse_manifest

OFFICIAL_MANIFEST_PATH = Path(__file__).resolve().parent.parent.parent / "manifests" / "kelva.json"


class ContractsTests(unittest.TestCase):
    def setUp(self) -> None:
        self.manifest = parse_manifest(json.loads(OFFICIAL_MANIFEST_PATH.read_text(encoding="utf-8")))
        self.comps = self.manifest.component_map()

    def test_version_extractors(self) -> None:
        self.assertEqual(parse_semver("v0.6.21"), (0, 6, 21))
        self.assertEqual(parse_semver("arch-harness 0.4.0"), (0, 4, 0))
        self.assertIsNone(parse_semver("invalid"))
        self.assertIsNone(parse_semver(None))

        self.assertEqual(parse_interface_version("1.15"), (1, 15))
        self.assertIsNone(parse_interface_version("1.15.0"))
        self.assertIsNone(parse_interface_version(None))

        self.assertEqual(extract_interface_version('{"interface": "2.14"}'), "2.14")
        self.assertIsNone(extract_interface_version("{bad"))
        self.assertIsNone(extract_interface_version('{"other": 1}'))
        self.assertIsNone(extract_interface_version(None))

        self.assertEqual(extract_plugin_version('{"version": "0.2.2"}'), "0.2.2")
        self.assertIsNone(extract_plugin_version("{bad"))
        self.assertIsNone(extract_plugin_version('{"name": "x"}'))
        self.assertIsNone(extract_plugin_version(None))

        toml = '[build-system]\nrequires = ["setuptools"]\n\n# comment\n[project]\nname = "role-hub"\nversion = "0.1.0"\n'
        self.assertEqual(extract_pyproject_version(toml), "0.1.0")
        self.assertIsNone(extract_pyproject_version("[tool.ruff]\nversion = \"9.9.9\"\n"))
        self.assertIsNone(extract_pyproject_version(None))

    def test_interface_json_contract_check(self) -> None:
        delegate = self.comps["delegate"]
        ok, finding = check_component_contract(delegate, "1.15", host="agy", location="delegate/interface.json")
        self.assertTrue(ok)
        self.assertIsNone(finding)

        ok_hi, _ = check_component_contract(delegate, "1.20", host="agy", location="delegate/interface.json")
        self.assertTrue(ok_hi)

        for bad in ("2.0", "1.10", "bad", None):
            ok_bad, f = check_component_contract(delegate, bad, host="claude", location="delegate/interface.json")
            self.assertFalse(ok_bad, msg=str(bad))
            assert f is not None
            self.assertEqual(f.code, "P4_CONTRACT_MISMATCH")
            self.assertEqual(f.severity, "YELLOW_CONFLICT")

    def test_semver_range_contract_check(self) -> None:
        from kelva.core.contracts import compare_semver, parse_semver_full

        arch = self.comps["arch-harness"]
        self.assertTrue(check_component_contract(arch, "0.4.0", host="global", location="cli")[0])
        self.assertTrue(check_component_contract(arch, "0.9.9", host="global", location="cli")[0])
        self.assertTrue(check_component_contract(arch, "0.4.1-alpha.1", host="global", location="cli")[0])
        self.assertTrue(check_component_contract(arch, "1.0.0-rc.1", host="global", location="cli")[0])
        self.assertFalse(check_component_contract(arch, "0.4.0-rc.1", host="global", location="cli")[0])
        self.assertFalse(check_component_contract(arch, "0.3.9", host="global", location="cli")[0])
        self.assertFalse(check_component_contract(arch, "1.0.0", host="global", location="cli")[0])

        # Direct SemVer 2.0.0 prerelease ordering checks.
        v_rc1 = parse_semver_full("1.0.0-rc.1")
        v_rc2 = parse_semver_full("1.0.0-rc.2")
        v_alpha = parse_semver_full("1.0.0-alpha")
        v_alpha1 = parse_semver_full("1.0.0-alpha.1")
        v_beta = parse_semver_full("1.0.0-1")
        v_rel = parse_semver_full("1.0.0")
        assert v_rc1 and v_rc2 and v_alpha and v_alpha1 and v_beta and v_rel
        self.assertEqual(compare_semver(v_rel, v_rel), 0)
        self.assertEqual(compare_semver(v_rc1, v_rc1), 0)
        self.assertEqual(compare_semver(v_rc1, v_rc2), -1)
        self.assertEqual(compare_semver(v_alpha, v_alpha1), -1)
        self.assertEqual(compare_semver(v_beta, v_alpha), -1)
        self.assertEqual(compare_semver(v_alpha, v_beta), 1)
        self.assertEqual(compare_semver(v_rc1, v_rel), -1)
        self.assertEqual(compare_semver(v_rel, v_rc1), 1)

        # Missing version on agent-skills does not trigger false conflict.
        skills = self.comps["agent-skills"]
        ok, finding = check_component_contract(skills, None, host="agy", location="agent-skills")
        self.assertTrue(ok)
        self.assertIsNone(finding)


if __name__ == "__main__":
    unittest.main()
