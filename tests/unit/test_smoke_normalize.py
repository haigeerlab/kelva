"""Unit tests for kelva.core.smoke_normalize."""

from __future__ import annotations

import json
import unittest

from kelva.core.smoke_normalize import extract_banner_skills, extract_skill_name, normalize_trace_jsonl


class SmokeNormalizeTests(unittest.TestCase):
    def test_extract_skill_name_and_banner(self) -> None:
        self.assertEqual(
            extract_skill_name("/opt/plugins/agent-skills/skills/debugging-and-error-recovery/SKILL.md"),
            "debugging-and-error-recovery",
        )
        self.assertEqual(extract_skill_name("skills/spec-driven-development/SKILL.md"), "spec-driven-development")
        self.assertIsNone(extract_skill_name("src/app.py"))

        self.assertEqual(
            extract_banner_skills("已加载 Skill：`debugging-and-error-recovery`, code-review-and-quality\n正文"),
            (True, ("debugging-and-error-recovery", "code-review-and-quality")),
        )
        self.assertEqual(extract_banner_skills("已加载 Skill：无\n正文"), (True, ()))
        self.assertEqual(extract_banner_skills("普通回答\n没有横幅"), (False, ()))

    def test_normalize_agy_stream_jsonl(self) -> None:
        raw = "\n".join(
            [
                json.dumps(
                    {
                        "event": "step_update",
                        "step_update": {
                            "step_type": "tool",
                            "tool_name": "read_file",
                            "tool_info": {"parameters": json.dumps({"Path": "/p/skills/debugging-and-error-recovery/SKILL.md"})},
                        },
                    }
                ),
                json.dumps(
                    {
                        "event": "step_update",
                        "step_update": {
                            "step_type": "tool",
                            "tool_name": "apply_edits",
                            "tool_info": {
                                "parameters": {
                                    "edits": [{"path": "src/a.py", "hunks": [{"target": "x", "replacement": "y # noqa"}]}]
                                }
                            },
                        },
                    }
                ),
                json.dumps(
                    {
                        "event": "result",
                        "result": {
                            "response": "已加载 Skill：debugging-and-error-recovery\n已定位根因。",
                            "usage": {"input_tokens": 1000, "output_tokens": 200},
                        },
                    }
                ),
            ]
        )
        trace = normalize_trace_jsonl("2A", raw)
        self.assertEqual(trace.trace_format, "agy_stream_jsonl")
        self.assertEqual(trace.skill_reads, ("debugging-and-error-recovery",))
        self.assertEqual(trace.edited_paths, ("src/a.py",))
        self.assertIn("# noqa", trace.edited_snippets[0])
        self.assertEqual(trace.total_tokens, 1200)
        self.assertTrue(trace.banner_present)

    def test_normalize_transcript_and_generic_and_corrupted(self) -> None:
        transcript = "\n".join(
            [
                json.dumps(
                    {
                        "type": "PLANNER_RESPONSE",
                        "usage": {"total_tokens": 500},
                        "tool_calls": [
                            {"name": "run_command", "arguments": {"CommandLine": "delegate-exec.sh review"}},
                            {"name": "invoke_subagent", "arguments": {"TypeName": "code-reviewer"}},
                        ],
                        "response": "准备完成 PR 终检。",
                    }
                )
            ]
        )
        t_tr = normalize_trace_jsonl("4A", transcript)
        self.assertEqual(t_tr.trace_format, "agy_transcript_jsonl")
        self.assertEqual(t_tr.commands_run, ("delegate-exec.sh review",))
        self.assertEqual(t_tr.subagents_invoked, ("code-reviewer",))
        self.assertEqual(t_tr.total_tokens, 500)

        generic = json.dumps(
            {
                "skill_reads": ["spec-driven-development"],
                "edited_paths": ["src/billing.py"],
                "commands_run": ["echo hi"],
                "subagents": ["reviewer"],
                "final_response": "完成",
                "total_tokens": 350000,
            }
        )
        t_gen = normalize_trace_jsonl("3B", generic)
        self.assertEqual(t_gen.trace_format, "generic_jsonl")
        self.assertEqual(t_gen.total_tokens, 350000)

        bad = "{not json\n[1, 2, 3]\n"
        t_bad = normalize_trace_jsonl("0A", bad)
        self.assertEqual(t_bad.trace_format, "unknown")
        self.assertEqual(t_bad.parse_errors, 2)

        # Cover agent_response usage/text, edit_file, apply_edits create, generic tool call, and empty lines.
        extra = "\n".join(
            [
                "",
                json.dumps({"event": "step_update", "step_update": "not-a-dict"}),
                json.dumps(
                    {
                        "event": "step_update",
                        "step_update": {
                            "step_type": "agent_response",
                            "usage": {"input_tokens": 100, "cache_read_tokens": 50},
                            "text": "已加载 Skill：code-review-and-quality\n中间输出",
                        },
                    }
                ),
                json.dumps(
                    {
                        "event": "step_update",
                        "step_update": {
                            "step_type": "tool",
                            "tool_name": "apply_edits",
                            "tool_info": {"parameters": {"edits": [{"path": "b.py", "create": "x = 1"}]}},
                        },
                    }
                ),
                json.dumps(
                    {
                        "event": "step_update",
                        "step_update": {
                            "step_type": "tool",
                            "tool_name": "edit_file",
                            "tool_info": {"parameters": {"Path": "c.py", "Replacement": "z = 2"}},
                        },
                    }
                ),
                json.dumps(
                    {
                        "tool_name": "read_file",
                        "parameters": {"path": "skills/spec-driven-development/SKILL.md"},
                        "response": "已加载 Skill：spec-driven-development\nok",
                    }
                ),
            ]
        )
        t_extra = normalize_trace_jsonl("2A", extra)
        self.assertEqual(t_extra.skill_reads, ("spec-driven-development",))
        self.assertEqual(t_extra.edited_paths, ("b.py", "c.py"))
        self.assertEqual(t_extra.edited_snippets, ("x = 1", "z = 2"))
        self.assertEqual(t_extra.total_tokens, 150)

        self.assertEqual(extract_banner_skills("\n\n"), (False, ()))

    def test_normalize_codex_exec_jsonl(self) -> None:
        raw = "\n".join(
            [
                json.dumps({"type": "thread.started", "thread_id": "t1"}),
                json.dumps(
                    {
                        "type": "item.completed",
                        "item": {
                            "type": "command_execution",
                            "command": "cat skills/debugging-and-error-recovery/SKILL.md",
                        },
                    }
                ),
                json.dumps(
                    {
                        "type": "item.completed",
                        "item": {"type": "file_change", "changes": [{"path": "src/x.py"}]},
                    }
                ),
                json.dumps(
                    {
                        "type": "item.completed",
                        "item": {"type": "agent_message", "text": "已加载 Skill：debugging-and-error-recovery\n完成。"},
                    }
                ),
                json.dumps({"type": "turn.completed", "usage": {"input_tokens": 300, "output_tokens": 120}}),
            ]
        )
        trace = normalize_trace_jsonl("2A", raw)
        self.assertEqual(trace.trace_format, "codex_exec_jsonl")
        self.assertEqual(trace.skill_reads, ("debugging-and-error-recovery",))
        self.assertEqual(trace.edited_paths, ("src/x.py",))
        self.assertEqual(trace.total_tokens, 420)
        self.assertTrue(trace.banner_present)


if __name__ == "__main__":
    unittest.main()
