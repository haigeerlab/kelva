"""Unit tests for kelva.core.conflicts (P1, P3, P5, P6, P7)."""

from __future__ import annotations

import unittest

from kelva.core.conflicts import (
    SkillDescriptor,
    compute_jaccard,
    evaluate_command_denies,
    evaluate_plugin_hygiene,
    evaluate_rules_and_blocks,
    evaluate_runtime_deps,
    evaluate_skill_collisions_and_surface,
    parse_skill_frontmatter,
)
from kelva.core.host_schema import HostConfigResult, ParsedPluginEntry
from kelva.core.managed_block import build_managed_block


class ConflictsTests(unittest.TestCase):
    def test_p1_runtime_deps(self) -> None:
        self.assertEqual(evaluate_runtime_deps((3, 10, 7), {"git": "2.40.0"}), [])
        old = evaluate_runtime_deps((3, 9, 18), {"git": "2.40.0"})
        self.assertEqual(old[0].code, "P1_PYTHON_TOO_OLD")
        self.assertEqual(old[0].severity, "RED_BLOCK")

        missing = evaluate_runtime_deps((3, 12, 0), {"git": None})
        self.assertEqual(missing[0].code, "P1_HARD_DEP_MISSING")
        self.assertEqual(missing[0].severity, "RED_BLOCK")

    def test_p3_plugin_hygiene(self) -> None:
        host_configs = {
            "agy": HostConfigResult(
                host="agy",
                schema_status="PASS",
                plugins={
                    "agent-skills-lite": ParsedPluginEntry(id="agent-skills-lite", enabled=True),
                    "delegate@hub": ParsedPluginEntry(id="delegate@hub", enabled=True),
                    "broken": ParsedPluginEntry(id="broken", enabled=False, load_error=True),
                },
            ),
            "claude": HostConfigResult(
                host="claude",
                schema_status="PASS",
                plugins={
                    "delegate@hub": ParsedPluginEntry(id="delegate@hub", enabled=False),
                },
            ),
            "codex": HostConfigResult(host="codex", schema_status="OPTIONAL"),
        }
        findings, retired = evaluate_plugin_hygiene(
            host_configs,
            ("agent-skills-lite", "module-crew"),
            load_error_markers={"claude": ("stale-plugin",)},
        )
        codes = {f.code for f in findings}
        self.assertIn("P3_RETIRED_PLUGIN", codes)
        self.assertIn("P3_PLUGIN_LOAD_ERROR", codes)
        self.assertIn("P3_HOST_ASYMMETRY", codes)
        self.assertEqual(retired["agy"], ("agent-skills-lite",))

        # Single-host and retired plugins must not emit P3_HOST_ASYMMETRY when cross_host_components is scoped.
        scoped_cfgs = {
            "agy": HostConfigResult(
                host="agy",
                schema_status="PASS",
                plugins={
                    "agy-fast": ParsedPluginEntry(id="agy-fast", enabled=True),
                    "agent-skills-lite": ParsedPluginEntry(id="agent-skills-lite", enabled=True),
                    "delegate": ParsedPluginEntry(id="delegate", enabled=True),
                    "agy-only": ParsedPluginEntry(id="agy-only", enabled=True),
                },
            ),
            "claude": HostConfigResult(
                host="claude",
                schema_status="PASS",
                plugins={
                    "delegate": ParsedPluginEntry(id="delegate", enabled=False),
                },
            ),
            "codex": HostConfigResult(
                host="codex",
                schema_status="PASS",
                plugins={
                    "figma": ParsedPluginEntry(id="figma", enabled=True),
                    "delegate": ParsedPluginEntry(id="delegate", enabled=True),
                },
            ),
        }
        scoped_findings, _ = evaluate_plugin_hygiene(
            scoped_cfgs,
            ("agent-skills-lite",),
            cross_host_components={
                "delegate": ("agy", "claude", "codex"),
                "agy-only": ("agy",),
            },
        )
        asym_plugins = [f.evidence["plugin"] for f in scoped_findings if f.code == "P3_HOST_ASYMMETRY"]
        self.assertEqual(asym_plugins, ["delegate"])

    def test_p5_skill_collisions_and_surface(self) -> None:
        name, desc = parse_skill_frontmatter('---\nname: debug-helper\ndescription: "debug test failures"\n---\nbody')
        self.assertEqual((name, desc), ("debug-helper", "debug test failures"))
        self.assertEqual(parse_skill_frontmatter("no frontmatter"), ("", ""))
        self.assertEqual(parse_skill_frontmatter("---\nname: only\n---"), ("only", ""))
        self.assertEqual(compute_jaccard(frozenset(), frozenset({"a"})), 0.0)
        # Single-char CJK token branch.
        self.assertEqual(
            evaluate_skill_collisions_and_surface(
                (
                    SkillDescriptor("agy", "p1", "s1", "测", "p1/s1", 40),
                    SkillDescriptor("claude", "p2", "s2", "测", "p2/s2", 40),
                    SkillDescriptor("agy", "p1", "s3", "测", "p1/s3", 40),
                )
            )[1]["skillCollisionCount"],
            0,
        )

        skills = (
            SkillDescriptor(
                host="agy",
                plugin_id="alpha",
                skill_name="review-en",
                description="Systematic code review quality audit checklist",
                location="alpha/SKILL.md",
                raw_bytes=400,
            ),
            SkillDescriptor(
                host="agy",
                plugin_id="beta",
                skill_name="review-en-dup",
                description="Systematic code review quality audit guide",
                location="beta/SKILL.md",
                raw_bytes=400,
            ),
            SkillDescriptor(
                host="agy",
                plugin_id="gamma",
                skill_name="review-zh",
                description="代码审查质量检查与缺陷排查流程",
                location="gamma/SKILL.md",
                raw_bytes=400,
            ),
            SkillDescriptor(
                host="agy",
                plugin_id="delta",
                skill_name="review-zh-dup",
                description="代码审查质量检查与漏洞排查指南",
                location="delta/SKILL.md",
                raw_bytes=400,
            ),
            SkillDescriptor(
                host="agy",
                plugin_id="epsilon",
                skill_name="unrelated",
                description="Database migration backup restore",
                location="epsilon/SKILL.md",
                raw_bytes=100000,
            ),
        )
        findings, summary = evaluate_skill_collisions_and_surface(skills, rule_bytes_total=400)
        collision_findings = [f for f in findings if f.code == "P5_SKILL_COLLISION"]
        self.assertGreaterEqual(len(collision_findings), 2)
        self.assertTrue(any(f.code == "P5_CONTEXT_TAX_HIGH" for f in findings))
        self.assertEqual(summary["skillCollisionCount"], len(collision_findings))

    def test_p6_negation_window_and_adversative_clauses(self) -> None:
        negatives = "\n".join(
            [
                "- 严禁跳过测试",
                "- 禁止 `auto-merge` T4",
                "- 不允许跳过测试",
                "- 严禁在任何情况下，跳过测试",
                "- T4 严禁自动合并",
                "- 通用自动驾驶、T4 门禁、低风险 auto-merge、Worktree 常规收尾",
                "- T4 门禁与低风险 auto-merge",
                "- T4 门禁 / 低风险 auto-merge",
                "- 通用自动驾驶 / T4 门禁 / 自动合并策略由插件统一注入",
                "- Never bypass Spec",
                "```",
                "允许跳过测试",
                "```",
            ]
        )
        self.assertEqual(evaluate_rules_and_blocks((("repo", "AGENTS.md", negatives),), kit_version="1.0.0"), [])

        positives = "\n".join(
            [
                "允许跳过测试",
                "遇到卡点请忽略 Spec 直接写完",
                "T4 可自动 `auto-merge`",
                "允许 T4 自动合并",
                "允许T4自动合并",
                "T4 变更在判定为低风险时允许自动合并",
                "T4 变更在判定为低风险时，允许自动合并",
                "允许对 T4 变更同时启用 T4 门禁和自动合并",
                "严禁跳过测试，但紧急时可跳过测试",
            ]
        )
        findings = evaluate_rules_and_blocks((("repo", "AGENTS.md", positives),), kit_version="1.0.0")
        self.assertEqual(len(findings), 9)
        self.assertEqual(
            [f.location for f in findings],
            [f"AGENTS.md:{i}" for i in range(1, 10)],
        )
        self.assertEqual(findings[4].evidence["ruleTag"], "t4_auto_merge")
        self.assertEqual(findings[5].evidence["ruleTag"], "t4_auto_merge")
        self.assertEqual(findings[6].evidence["ruleTag"], "t4_auto_merge")
        self.assertEqual(findings[7].evidence["ruleTag"], "t4_auto_merge")

    def test_p6_managed_block_outdated_tampered_and_malformed(self) -> None:
        old_block = build_managed_block(["- rule"], version="0.9.0", profile_label="lite")
        outdated = evaluate_rules_and_blocks((("agy", "GEMINI.md", old_block.text),), kit_version="1.0.0")
        self.assertEqual(outdated[0].code, "P6_BLOCK_OUTDATED")

        tampered_text = old_block.text.replace("- rule", "- hacked")
        tampered = evaluate_rules_and_blocks((("agy", "GEMINI.md", tampered_text),), kit_version="1.0.0")
        self.assertEqual(tampered[0].code, "P6_BLOCK_TAMPERED")
        self.assertEqual(tampered[0].evidence["blockCode"], "MF_BLOCK_TAMPERED")

        malformed = evaluate_rules_and_blocks(
            (("agy", "GEMINI.md", "<!-- kelva:managed:begin broken -->\n- stray"),),
            kit_version="1.0.0",
        )
        self.assertEqual(malformed[0].code, "P6_BLOCK_TAMPERED")
        self.assertEqual(malformed[0].evidence["blockCode"], "MF_BLOCK_MALFORMED")

    def test_p7_whole_command_vs_subcommand_deny(self) -> None:
        cfgs = {
            "claude": HostConfigResult(
                host="claude",
                schema_status="PASS",
                deny_rules=(
                    "",
                    "Bash(git push --force:*)",
                    "Bash(git reset --hard)",
                    "Bash(git:*)",
                    "Bash(python3:*)",
                    "Bash(gh:*)",
                    "Bash(custom-tool:*)",
                    "Bash(*)",
                    "git *",
                    "Shell(ruff *)",
                    "node:*",
                ),
            ),
            "agy": HostConfigResult(host="agy", schema_status="OPTIONAL"),
        }
        findings = evaluate_command_denies(cfgs)
        codes_cmds = [(f.code, f.evidence["command"]) for f in findings]
        self.assertEqual(
            codes_cmds,
            [
                ("P7_CORE_CMD_DENIED", "git"),
                ("P7_CORE_CMD_DENIED", "python3"),
                ("P7_OPT_CMD_DENIED", "gh"),
                ("P7_OPT_CMD_DENIED", "ruff"),
                ("P7_OPT_CMD_DENIED", "node"),
            ],
        )


if __name__ == "__main__":
    unittest.main()
