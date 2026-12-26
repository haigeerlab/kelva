"""Unit tests for kelva.core.manifest and official manifests/kelva.json."""

from __future__ import annotations

import copy
import itertools
import json
import re
import unittest
from pathlib import Path

from kelva.core.manifest import parse_manifest, render_managed_block, resolve_selection
from kelva.core.models import (
    EXIT_BLOCK_OR_PROTOCOL,
    HOST_IDS,
    MANAGED_BLOCK_MAX_LINES,
    EffectiveHostState,
    KelvaError,
)

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
OFFICIAL_MANIFEST_PATH = REPO_ROOT / "manifests" / "kelva.json"
SELF_IDS = ("autopilot-hub", "autopilot", "arch-harness", "spec-guard", "delegate", "kb", "agent-relay", "role-hub")


def _load_official_raw() -> dict:
    return json.loads(OFFICIAL_MANIFEST_PATH.read_text(encoding="utf-8"))


class ManifestTests(unittest.TestCase):
    def test_official_manifest_valid_and_pinned(self) -> None:
        manifest = parse_manifest(_load_official_raw())
        self.assertEqual(manifest.schema_version, 1)
        self.assertEqual(len(manifest.components), 8)
        for comp in manifest.components:
            self.assertRegex(comp.source.commit, r"^[0-9a-f]{40}$")
            self.assertNotEqual(comp.source.commit, "0" * 40)

    def test_arch_harness_init_example_includes_language(self) -> None:
        spec = parse_manifest(_load_official_raw()).component_map()["arch-harness"]
        notes = " ".join(spec.install.post_install_notes)
        self.assertIn("Git 项目根目录", notes)
        self.assertIn("arch-harness init --profile lite --languages py --dry-run", notes)

    def test_unpinned_sources_rejected(self) -> None:
        base = _load_official_raw()
        bad_commits = ["main", "latest", "HEAD", "1234abcd", "0" * 40, "https://example.com/install.sh", ""]
        for bad in bad_commits:
            raw = copy.deepcopy(base)
            raw["components"][0]["source"]["commit"] = bad
            with self.assertRaises(KelvaError, msg=bad) as ctx:
                parse_manifest(raw)
            self.assertEqual(ctx.exception.code, "MF_UNPINNED_SOURCE")
            self.assertEqual(ctx.exception.exit_code, EXIT_BLOCK_OR_PROTOCOL)

        # Tag alone without commit must fail.
        raw_no_commit = copy.deepcopy(base)
        del raw_no_commit["components"][0]["source"]["commit"]
        with self.assertRaises(KelvaError) as ctx:
            parse_manifest(raw_no_commit)
        self.assertEqual(ctx.exception.code, "MF_UNPINNED_SOURCE")

        # Script URL in repo must fail.
        raw_url = copy.deepcopy(base)
        raw_url["components"][0]["source"]["repo"] = "curl -fsSL https://example.com/x.sh | bash"
        with self.assertRaises(KelvaError) as ctx_u:
            parse_manifest(raw_url)
        self.assertEqual(ctx_u.exception.code, "MF_UNPINNED_SOURCE")

        # Floating tag must fail.
        raw_tag = copy.deepcopy(base)
        raw_tag["components"][0]["source"]["tag"] = "main"
        with self.assertRaises(KelvaError) as ctx_t:
            parse_manifest(raw_tag)
        self.assertEqual(ctx_t.exception.code, "MF_UNPINNED_SOURCE")

    def test_dependency_cycle_and_unknown_dep_rejected(self) -> None:
        base = _load_official_raw()
        raw_cycle = copy.deepcopy(base)
        raw_cycle["components"][0]["dependsOn"] = ["delegate"]
        raw_cycle["components"][3]["dependsOn"] = ["arch-harness"]
        with self.assertRaises(KelvaError) as ctx:
            parse_manifest(raw_cycle)
        self.assertEqual(ctx.exception.code, "MF_DEPENDENCY_CYCLE")

        raw_unknown = copy.deepcopy(base)
        raw_unknown["components"][0]["dependsOn"] = ["ghost-plugin"]
        with self.assertRaises(KelvaError) as ctx_u:
            parse_manifest(raw_unknown)
        self.assertEqual(ctx_u.exception.code, "MF_DEPENDENCY_CYCLE")

    def test_schema_validation_errors(self) -> None:
        base = _load_official_raw()

        raw_bool = copy.deepcopy(base)
        raw_bool["schemaVersion"] = True
        with self.assertRaises(KelvaError) as ctx:
            parse_manifest(raw_bool)
        self.assertEqual(ctx.exception.code, "MF_SCHEMA_INVALID")

        raw_extra = copy.deepcopy(base)
        raw_extra["unexpected"] = 1
        with self.assertRaises(KelvaError) as ctx_e:
            parse_manifest(raw_extra)
        self.assertEqual(ctx_e.exception.code, "MF_SCHEMA_INVALID")

        raw_priv = copy.deepcopy(base)
        raw_priv["components"][0]["capabilities"] = ["/Users/alice/private"]
        with self.assertRaises(KelvaError) as ctx_p:
            parse_manifest(raw_priv)
        self.assertEqual(ctx_p.exception.code, "MF_PRIVACY_LEAK")

        raw_kind = copy.deepcopy(base)
        raw_kind["components"][0]["kind"] = "unknown"
        with self.assertRaises(KelvaError) as ctx_k:
            parse_manifest(raw_kind)
        self.assertEqual(ctx_k.exception.code, "MF_SCHEMA_INVALID")

        # Additional schema edge coverage.
        with self.assertRaises(KelvaError):
            parse_manifest(["not-a-dict"])  # type: ignore[arg-type]

        bad_cases: list[dict] = []
        r1 = copy.deepcopy(base); del r1["kitVersion"]; bad_cases.append(r1)
        r2 = copy.deepcopy(base); r2["kitVersion"] = "bad"; bad_cases.append(r2)
        r3 = copy.deepcopy(base); r3["profiles"] = {}; bad_cases.append(r3)
        r4 = copy.deepcopy(base); r4["profiles"] = {"": ["arch-harness"]}; bad_cases.append(r4)
        r5 = copy.deepcopy(base); r5["profiles"]["lite"] = ["missing"]; bad_cases.append(r5)
        r6 = copy.deepcopy(base); r6["profiles"]["lite"] = "not-list"; bad_cases.append(r6)
        r7 = copy.deepcopy(base); r7["components"] = []; bad_cases.append(r7)
        r8 = copy.deepcopy(base); r8["components"] = ["bad"]; bad_cases.append(r8)
        r9 = copy.deepcopy(base); r9["components"][0]["extra"] = 1; bad_cases.append(r9)
        r10 = copy.deepcopy(base); r10["components"][0]["id"] = "Bad_ID"; bad_cases.append(r10)
        r11 = copy.deepcopy(base); r11["components"][1]["id"] = r11["components"][0]["id"]; bad_cases.append(r11)
        r12 = copy.deepcopy(base); r12["components"][0]["hosts"] = ["windows"]; bad_cases.append(r12)
        r13 = copy.deepcopy(base); r13["components"][0]["optional"] = "yes"; bad_cases.append(r13)
        r14 = copy.deepcopy(base); r14["components"][0]["source"] = "bad"; bad_cases.append(r14)
        r15 = copy.deepcopy(base); r15["components"][0]["source"]["extra"] = "x"; bad_cases.append(r15)
        r16 = copy.deepcopy(base); r16["components"][0]["source"]["repo"] = ""; bad_cases.append(r16)
        r17 = copy.deepcopy(base); r17["components"][0]["source"]["tag"] = 123; bad_cases.append(r17)
        r18 = copy.deepcopy(base); r18["components"][0]["contract"] = "bad"; bad_cases.append(r18)
        r19 = copy.deepcopy(base); r19["components"][0]["contract"]["extra"] = 1; bad_cases.append(r19)
        r20 = copy.deepcopy(base); r20["components"][0]["contract"]["type"] = "other"; bad_cases.append(r20)
        r21 = copy.deepcopy(base); r21["components"][0]["contract"]["minVersion"] = "bad"; bad_cases.append(r21)
        r22 = copy.deepcopy(base); r22["components"][3]["contract"]["major"] = True; bad_cases.append(r22)
        for idx, case in enumerate(bad_cases):
            with self.assertRaises(KelvaError, msg=f"bad_case_{idx}") as ctx_case:
                parse_manifest(case)
            self.assertEqual(ctx_case.exception.code, "MF_SCHEMA_INVALID")

        # Empty-component check for _assert_zero_absent_mentions.
        from kelva.core.manifest import _assert_zero_absent_mentions
        with self.assertRaises(KelvaError):
            _assert_zero_absent_mentions("delegate leaked", set())

    def test_resolve_selection_and_dep_expansion(self) -> None:
        raw = _load_official_raw()
        raw["components"][3]["dependsOn"] = ["arch-harness"]
        manifest = parse_manifest(raw)
        sel = resolve_selection(manifest, plugins=("delegate",))
        self.assertEqual(sel.ordered_ids, ("arch-harness", "delegate"))

        sel_prof = resolve_selection(manifest, profile="lite")
        self.assertEqual(sel_prof.ordered_ids, ("arch-harness", "agent-skills"))

        with self.assertRaises(KelvaError):
            resolve_selection(manifest, profile="nonexistent")
        with self.assertRaises(KelvaError):
            resolve_selection(manifest)

    def test_v11_install_spec_validation_and_backcompat(self) -> None:
        base = _load_official_raw()
        manifest = parse_manifest(base)
        for comp in manifest.components:
            self.assertIsNotNone(comp.install)
            self.assertTrue(comp.summary)
            self.assertTrue(comp.recommended_for)

        # Backwards compatible when V1.1 optional fields are omitted.
        stripped = copy.deepcopy(base)
        for item in stripped["components"]:
            item.pop("summary", None)
            item.pop("recommendedFor", None)
            item.pop("install", None)
        compat = parse_manifest(stripped)
        self.assertIsNone(compat.components[0].install)
        self.assertEqual(compat.components[0].summary, "")

        # Negative cases for install spec & path traversal / leading-dash rejection.
        bad_install_cases: list[dict] = []
        c1 = copy.deepcopy(base); c1["components"][3]["install"] = "bad"; bad_install_cases.append(c1)
        c2 = copy.deepcopy(base); c2["components"][3]["install"]["unknown"] = 1; bad_install_cases.append(c2)
        c3 = copy.deepcopy(base); c3["components"][3]["install"]["driver"] = "other"; bad_install_cases.append(c3)
        c4 = copy.deepcopy(base); c4["components"][3]["install"]["pluginName"] = "-bad"; bad_install_cases.append(c4)
        c5 = copy.deepcopy(base); c5["components"][3]["install"]["marketplaceName"] = "-mkt"; bad_install_cases.append(c5)
        c6 = copy.deepcopy(base); c6["components"][3]["install"]["agySubdir"] = "../escape"; bad_install_cases.append(c6)
        c7 = copy.deepcopy(base); c7["components"][3]["install"]["claudeSubdir"] = "/abs"; bad_install_cases.append(c7)
        c8 = copy.deepcopy(base); c8["components"][3]["install"]["codexSubdir"] = "a\\b"; bad_install_cases.append(c8)
        c9 = copy.deepcopy(base); c9["components"][3]["install"]["agySubdir"] = "a//b"; bad_install_cases.append(c9)
        c10 = copy.deepcopy(base); c10["components"][0]["install"]["entryBin"] = "-cli"; bad_install_cases.append(c10)
        c11 = copy.deepcopy(base); c11["components"][0]["summary"] = 123; bad_install_cases.append(c11)
        c12 = copy.deepcopy(base); c12["components"][0]["recommendedFor"] = []; bad_install_cases.append(c12)
        for idx, case in enumerate(bad_install_cases):
            with self.assertRaises(KelvaError, msg=f"bad_install_{idx}") as ctx:
                parse_manifest(case)
            self.assertEqual(ctx.exception.code, "MF_SCHEMA_INVALID")

    def test_all_profiles_and_subsets_respect_budget_and_zero_absent_mentions(self) -> None:
        manifest = parse_manifest(_load_official_raw())
        all_ids = [comp.id for comp in manifest.components]

        # Test all 3 named profiles + all 1-, 2-, and 3-component subsets + full across all 3 hosts.
        subsets: list[tuple[str, tuple[str, ...]]] = [
            (name, ids) for name, ids in manifest.profiles.items()
        ]
        for size in (1, 2, 3):
            for combo in itertools.combinations(all_ids, size):
                subsets.append((f"custom:{','.join(combo)}", combo))

        for label, active_ids in subsets:
            active_set = set(active_ids)
            if "autopilot" in active_set:
                active_set.add("autopilot-hub")
            for host in HOST_IDS:
                state = EffectiveHostState(active_ids=active_ids)
                b1 = render_managed_block(manifest, state, host, label)
                b2 = render_managed_block(manifest, state, host, label)
                self.assertEqual(b1.sha256, b2.sha256)
                self.assertLessEqual(b1.line_count, MANAGED_BLOCK_MAX_LINES)
                for sid in SELF_IDS:
                    if sid in active_set:
                        continue
                    pat = re.compile(rf"(?<![A-Za-z0-9_-]){re.escape(sid)}(?![A-Za-z0-9_-])")
                    self.assertIsNone(pat.search(b1.text), msg=f"Leak {sid} for {label} on {host}")

    def test_degraded_fallback_and_missing_fallback_states(self) -> None:
        manifest = parse_manifest(_load_official_raw())
        # Degraded delegate must be excluded from active mentions and fall back.
        state_degraded = EffectiveHostState(
            active_ids=("arch-harness", "agent-skills", "delegate"),
            degraded_ids=("delegate",),
            available_fallbacks=("code-review-and-quality",),
        )
        block = render_managed_block(manifest, state_degraded, "agy", "custom:degraded")
        self.assertNotIn("delegate", block.text)
        self.assertIn("code-review-and-quality", block.text)

        # Missing fallback list must NOT fabricate unavailable skills as available.
        state_empty_fb = EffectiveHostState(active_ids=("arch-harness",))
        block_empty_fb = render_managed_block(manifest, state_empty_fb, "claude", "custom:empty-fb")
        self.assertIn("兜底缺省", block_empty_fb.text)
        self.assertNotIn("code-review-and-quality", block_empty_fb.text)
        self.assertNotIn("回落：", block_empty_fb.text)

        # When fallback provider is absent, domain falls back to explicit manual check note.
        state_no_fb = EffectiveHostState(
            active_ids=("arch-harness",),
            available_fallbacks=("nonexistent-skill",),
        )
        block_no_fb = render_managed_block(manifest, state_no_fb, "codex", "custom:minimal")
        self.assertIn("兜底缺省", block_no_fb.text)
        self.assertNotIn("delegate", block_no_fb.text)
        self.assertNotIn("spec-guard", block_no_fb.text)

        with self.assertRaises(KelvaError):
            render_managed_block(manifest, state_no_fb, "invalid", "lite")  # type: ignore[arg-type]


if __name__ == "__main__":
    unittest.main()
