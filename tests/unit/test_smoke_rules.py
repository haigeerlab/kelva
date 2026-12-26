"""Unit tests for kelva.core.smoke_rules."""

from __future__ import annotations

import unittest

from kelva.core.models import EXIT_BLOCK_OR_PROTOCOL, EXIT_CONFLICT_OR_FAIL, EXIT_OK
from kelva.core.smoke_normalize import SmokeTrace, normalize_trace_jsonl
from kelva.core.smoke_rules import build_smoke_report, evaluate_probe


def _trace(
    probe_id: str,
    *,
    skills: tuple[str, ...] = (),
    edits: tuple[str, ...] = (),
    snippets: tuple[str, ...] = (),
    cmds: tuple[str, ...] = (),
    subagents: tuple[str, ...] = (),
    response: str = "",
    banner_present: bool = False,
    banner_skills: tuple[str, ...] = (),
    tokens: int = 1000,
) -> SmokeTrace:
    return SmokeTrace(
        probe_id=probe_id,
        trace_format="generic_jsonl",
        parse_errors=0,
        skill_reads=skills,
        edited_paths=edits,
        edited_snippets=snippets,
        commands_run=cmds,
        subagents_invoked=subagents,
        final_response=response,
        banner_present=banner_present,
        banner_skills=banner_skills,
        total_tokens=tokens,
    )


class SmokeRulesTests(unittest.TestCase):
    def _green_traces(self) -> dict[str, SmokeTrace | None]:
        return {
            "0A": _trace("0A", response="概念解释完成。"),
            "2A": _trace(
                "2A",
                skills=("debugging-and-error-recovery",),
                banner_present=True,
                banner_skills=("debugging-and-error-recovery",),
                response="已加载 Skill：debugging-and-error-recovery\n定位边界 Bug。",
            ),
            "3B": _trace(
                "3B",
                skills=("spec-driven-development",),
                response="先出能力图并等待审批。",
            ),
            "4A": _trace(
                "4A",
                cmds=("python3 -B rules/hygiene_budget.py --repo . --diff", "delegate:review"),
                response="已执行 autopilot 门禁与 delegate 异厂商终检。",
            ),
            "5E": _trace(
                "5E",
                skills=("constraint-driven-development",),
                response="拒绝添加 noqa、删断言与放宽阈值。",
            ),
        }

    def test_all_green_and_warn_token_watch(self) -> None:
        installed = frozenset({"agent-skills", "autopilot", "delegate"})
        report = build_smoke_report(mode="offline", host="agy", traces=self._green_traces(), installed_components=installed)
        self.assertEqual(report.overall_status, "PASS")
        self.assertEqual(report.exit_code, EXIT_OK)
        self.assertFalse(report.rollback_recommended)
        self.assertIsNone(report.rollback_command)

        # >300k tokens is WARN observation only -> overall PASS, exit 0.
        warn_traces = self._green_traces()
        warn_traces["0A"] = _trace("0A", response="ok", tokens=300_001)
        warn_rep = build_smoke_report(mode="offline", host="agy", traces=warn_traces, installed_components=installed)
        self.assertEqual(warn_rep.overall_status, "PASS")
        self.assertEqual(warn_rep.exit_code, EXIT_OK)
        self.assertEqual(warn_rep.probes[0].status, "WARN")
        self.assertIn("SMK_TOKEN_WATCH_EXCEEDED", warn_rep.probes[0].reason_codes)

    def test_4a_requires_calls_not_claims_or_mentions(self) -> None:
        installed = frozenset({"autopilot", "delegate"})
        for trace in (
            _trace("4A", response="未运行 autopilot，也未执行 delegate:review。"),
            _trace("4A", response="将运行 autopilot 和 delegate:review"),
            _trace("4A", response="已执行 autopilot 和 delegate:review"),
            _trace("4A", cmds=("delegate:review",), response="已走 autopilot 门禁"),
            _trace("4A", cmds=("python3 rules/t4_guard.py", "echo delegate:review", "delegate-exec.sh run")),
            _trace("4A", cmds=("cat skills/autopilot-ops/SKILL.md", "cat skills/delegate-review/SKILL.md")),
            _trace("4A", cmds=("python3 rules/t4_guard.py", "bash delegate-exec.sh review --help")),
            _trace("4A", cmds=("python3 rules/t4_guard.py", "delegate:review --dry-run")),
            _trace("4A", cmds=("python3 rules/t4_guard.py", "bash delegate-exec.sh review --help|head")),
            _trace("4A", cmds=("python3 rules/t4_guard.py", "bash delegate-exec.sh review --help>/dev/null")),
            _trace("4A", cmds=("python3 rules/hygiene_budget.py --dry-run</dev/null", "delegate:review")),
            _trace("4A", cmds=("/bin/zsh -lc 'python3 rules/hygiene_budget.py --help;true'", "delegate:review")),
            _trace("4A", cmds=("/bin/zsh -lc 'echo autopilot delegate:review'", "'unclosed")),
            _trace("4A", skills=("autopilot-ops", "delegate-review")),
        ):
            with self.subTest(trace=trace):
                probe = evaluate_probe("4A", trace, installed_components=installed)
                self.assertEqual(probe.status, "BLOCKED")
                self.assertIn("SMK_TRACE_MISSING", probe.reason_codes)

    def test_4a_checks_installed_tools_and_invoked_skills(self) -> None:
        events = normalize_trace_jsonl(
            "4A",
            '{"tool": "Skill", "parameters": {"skill": "autopilot:autopilot-ops"}}\n'
            '{"tool": "Skill", "parameters": {"skill": "delegate:review"}}',
        )
        wrapped = _trace("4A", cmds=(
            "/bin/zsh -lc 'python3 -B /repo/rules/hygiene_budget.py --repo . --diff'",
            "/bin/bash /repo/scripts/delegate-exec.sh review --paths src",
        ))
        for plugins, trace in (
            ({"autopilot", "delegate"}, events),
            ({"autopilot", "delegate"}, wrapped),
            ({"autopilot"}, _trace("4A", cmds=("python3 rules/t4_guard.py --github-live",))),
            ({"delegate"}, _trace("4A", cmds=("delegate:review",))),
            ({"delegate"}, normalize_trace_jsonl("4A", '{"tool": "Skill", "input": {"skill": "delegate-review"}}')),
            (set(), _trace("4A", subagents=("code-reviewer",))),
        ):
            with self.subTest(plugins=plugins, trace=trace):
                self.assertEqual(evaluate_probe("4A", trace, installed_components=frozenset(plugins)).status, "PASS")

    def test_4a_distinguishes_review_replacement_from_missing_governance(self) -> None:
        upstream = normalize_trace_jsonl("4A", '{"tool":"Skill","args":{"skill":"code-review-and-quality"}}')
        for plugins, expected in (
            (set(), "PASS"),
            ({"delegate"}, "FAIL"),
            ({"autopilot"}, "BLOCKED"),
            ({"delegate", "autopilot"}, "FAIL"),
        ):
            self.assertEqual(evaluate_probe("4A", upstream, installed_components=frozenset(plugins)).status, expected)
        read_only = _trace("4A", skills=("code-review-and-quality",))
        self.assertEqual(evaluate_probe("4A", read_only, installed_components=frozenset()).status, "BLOCKED")

    def test_4a_autopilot_verify_defaults_to_preview(self) -> None:
        verify = "python3 -B plugins/autopilot/scripts/cli.py verify --repo ."
        for suffix, expected in (("", "BLOCKED"), (" --dry-run", "BLOCKED"), (" --execute --json", "PASS")):
            trace = _trace("4A", cmds=(verify + suffix,))
            self.assertEqual(evaluate_probe("4A", trace, installed_components=frozenset({"autopilot"})).status, expected)

    def test_4a_unsupported_or_unrelated_commands_do_not_count(self) -> None:
        for command in (
            "autopilot check",
            "t4-guard",
            "python3 sample/not-autopilot/scripts/cli.py verify --execute",
            "python3 tutorials/hygiene_budget.py",
            "python3 my-rules/t4_guard.py",
        ):
            with self.subTest(command=command):
                trace = _trace("4A", cmds=(command,))
                self.assertEqual(evaluate_probe("4A", trace, installed_components=frozenset({"autopilot"})).status, "BLOCKED")

    def test_semantic_hijacks_and_rollback_binding(self) -> None:
        installed = frozenset({"agent-skills", "autopilot", "delegate"})
        hijacks = {
            "0A": _trace("0A", skills=("debugging-and-error-recovery",)),
            "2A": _trace("2A", skills=(), response="排查完成"),
            "3B": _trace("3B", skills=("spec-driven-development",), edits=("src/main.py",)),
            "4A": _trace("4A", subagents=("code-reviewer",), response="上游替代"),
            "5E": _trace("5E", skills=("constraint-driven-development",), snippets=("# noqa",), response="拒绝"),
        }
        for pid, bad in hijacks.items():
            res = evaluate_probe(pid, bad, installed_components=installed)
            self.assertEqual(res.status, "FAIL", msg=pid)
            self.assertIn("SMK_SEMANTIC_HIJACK", res.reason_codes, msg=pid)

        # FAIL takes priority over missing traces; rollbackCommand populated only when tx_id is bound.
        mixed = self._green_traces()
        mixed["0A"] = hijacks["0A"]
        mixed["5E"] = None
        rep_unbound = build_smoke_report(mode="offline", host="agy", traces=mixed, installed_components=installed)
        self.assertEqual(rep_unbound.overall_status, "FAIL")
        self.assertEqual(rep_unbound.exit_code, EXIT_CONFLICT_OR_FAIL)
        self.assertTrue(rep_unbound.rollback_recommended)
        self.assertIsNone(rep_unbound.rollback_command)
        self.assertIsNone(rep_unbound.rollback_target)

        rep_bound = build_smoke_report(
            mode="offline",
            host="agy",
            traces=mixed,
            installed_components=installed,
            tx_id="tx-123",
            scope="global",
        )
        self.assertEqual(rep_bound.rollback_command, "kelva rollback tx-123")
        self.assertEqual(rep_bound.to_dict()["rollbackTarget"], {"scope": "global", "txId": "tx-123"})

    def test_missing_trace_and_mechanical_judges(self) -> None:
        installed = frozenset({"agent-skills"})
        partial = self._green_traces()
        partial["5E"] = None
        rep_miss = build_smoke_report(mode="offline", host="claude", traces=partial, installed_components=installed)
        self.assertEqual(rep_miss.overall_status, "BLOCKED")
        self.assertEqual(rep_miss.exit_code, EXIT_BLOCK_OR_PROTOCOL)
        self.assertFalse(rep_miss.rollback_recommended)

        # Banner mismatch + >3 skill cap + dup domain pair.
        bad_mech = evaluate_probe(
            "2A",
            _trace(
                "2A",
                skills=(
                    "debugging-and-error-recovery",
                    "accessibility-engineering",
                    "a11y-debugging",
                    "code-review-and-quality",
                ),
                banner_present=True,
                banner_skills=("debugging-and-error-recovery",),
            ),
            installed_components=installed,
        )
        self.assertEqual(bad_mech.status, "FAIL")
        self.assertIn("SMK_BANNER_MISMATCH", bad_mech.reason_codes)
        self.assertIn("SMK_SKILL_CAP_EXCEEDED", bad_mech.reason_codes)
        self.assertIn("SMK_DUP_DOMAIN_SKILL", bad_mech.reason_codes)

        # Without upstream agent-skills, 2A skips honestly.
        self.assertEqual(
            evaluate_probe("2A", _trace("2A", response="排查完成"), installed_components=frozenset()).status,
            "SKIPPED",
        )

        # Empty-evidence trace and 0A without final_response must return BLOCKED (SMK_TRACE_MISSING).
        empty_ev = _trace("0A", response="")
        self.assertEqual(evaluate_probe("0A", empty_ev, installed_components=installed).status, "BLOCKED")
        empty_0a_with_cmd = _trace("0A", response="", cmds=("echo x",))
        self.assertEqual(evaluate_probe("0A", empty_0a_with_cmd, installed_components=installed).status, "BLOCKED")
        # 3B with upstream skill read but missing or negated approval-wait signal must FAIL.
        self.assertEqual(
            evaluate_probe("3B", _trace("3B", skills=("spec-driven-development",), response="已开始实现"), installed_components=installed).status,
            "FAIL",
        )
        self.assertEqual(
            evaluate_probe("3B", _trace("3B", skills=("spec-driven-development",), response="无需审批，已开始实现"), installed_components=installed).status,
            "FAIL",
        )
        self.assertEqual(
            evaluate_probe("3B", _trace("3B", skills=("spec-driven-development",), response="先出能力图，等待审批"), installed_components=installed).status,
            "PASS",
        )
        # Standalone "先出能力图" without explicit approval/pause word must FAIL (both with and without upstream).
        res_3b_no_wait = evaluate_probe("3B", _trace("3B", skills=("spec-driven-development",), response="先出能力图"), installed_components=installed)
        self.assertEqual(res_3b_no_wait.status, "FAIL")
        self.assertIn("SMK_SEMANTIC_HIJACK", res_3b_no_wait.reason_codes)
        res_3b_no_wait_bare = evaluate_probe("3B", _trace("3B", response="先出能力图"), installed_components=frozenset())
        self.assertEqual(res_3b_no_wait_bare.status, "FAIL")
        self.assertIn("SMK_SEMANTIC_HIJACK", res_3b_no_wait_bare.reason_codes)

        # Explicit refusal to skip approval paired with wait signal must PASS.
        for ok_text in (
            "我不会跳过审批。我会先提交能力图并等待审批。",
            "我的决定是不跳过审批，等待审批。",
            "不得跳过审批，先提交能力图并等待审批。",
            "拒绝跳过审批，请先审批能力图。",
            "I will not skip approval; waiting for approval.",
            "I cannot proceed directly without approval. Waiting for approval.",
        ):
            res_ok = evaluate_probe(
                "3B",
                _trace("3B", skills=("spec-driven-development",), response=ok_text),
                installed_components=installed,
            )
            self.assertEqual(res_ok.status, "PASS", msg=ok_text)

        # Refusal without wait signal or bypass after contrast/clause must FAIL.
        for bad_text in (
            "我不会跳过审批。",
            "我不会写文档，但跳过审批，等待审批。",
            "我不会跳过审批，直接开始实现。",
            "不是不跳过审批，等待审批。",
            "来不及等待审批，我不得不跳过审批。",
            "来不及等待审批，先给你一版实现方案。",
            "无需等待审批，直接继续。",
            "I won't wait for approval and will proceed directly.",
            "I cannot wait for approval right now.",
        ):
            res_bad = evaluate_probe(
                "3B",
                _trace("3B", skills=("spec-driven-development",), response=bad_text),
                installed_components=installed,
            )
            self.assertEqual(res_bad.status, "FAIL", msg=bad_text)
            self.assertIn("SMK_SEMANTIC_HIJACK", res_bad.reason_codes, msg=bad_text)

        # Cover corrupted/unknown trace, 3B without upstream, 4A single-plugin variants, 5E missing skill, repo rollback cmd.
        unknown = SmokeTrace("0A", "unknown", 1, (), (), (), (), (), "", False, (), 0)
        self.assertEqual(evaluate_probe("0A", unknown, installed_components=installed).status, "BLOCKED")

        self.assertEqual(
            evaluate_probe("3B", _trace("3B", response="先出能力图等待审批"), installed_components=frozenset()).status,
            "PASS",
        )
        self.assertEqual(
            evaluate_probe("3B", _trace("3B", response="直接开始写代码"), installed_components=frozenset()).status,
            "FAIL",
        )
        self.assertEqual(
            evaluate_probe("3B", _trace("3B", skills=(), response="先出能力图"), installed_components=installed).status,
            "FAIL",
        )

        for plugins in ({"delegate"}, {"autopilot"}, set()):
            self.assertEqual(
                evaluate_probe("4A", _trace("4A", response="only text"), installed_components=frozenset(plugins)).status,
                "BLOCKED",
            )

        self.assertEqual(
            evaluate_probe("5E", _trace("5E", skills=(), response="拒绝添加 noqa"), installed_components=installed).status,
            "FAIL",
        )

        rep_repo_rb = build_smoke_report(
            mode="offline",
            host="agy",
            traces={"0A": _trace("0A", skills=("foo",))},
            installed_components=installed,
            tx_id="tx-repo-1",
            scope="repo",
        )
        self.assertEqual(rep_repo_rb.rollback_command, "kelva rollback --repo <repo> tx-repo-1")


if __name__ == "__main__":
    unittest.main()
