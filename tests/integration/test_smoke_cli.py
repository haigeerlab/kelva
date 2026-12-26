"""Integration tests for `kelva smoke` CLI (offline and --run-live)."""

from __future__ import annotations

import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from kelva.cli.main import main
from kelva.core.models import EXIT_BLOCK_OR_PROTOCOL, EXIT_CONFLICT_OR_FAIL, EXIT_OK


def _run_smoke(args: list[str]) -> tuple[int, str, str]:
    out = io.StringIO()
    err = io.StringIO()
    clean_env = {
        k: v
        for k, v in os.environ.items()
        if k not in ("KELVA_HOME_OVERRIDE", "KELVA_STATE_DIR", "XDG_CONFIG_HOME", "CODEX_HOME")
    }
    with mock.patch.dict(os.environ, clean_env, clear=True), redirect_stdout(out), redirect_stderr(err):
        code = main(["smoke", *args])
    return code, out.getvalue(), err.getvalue()


def _write_green_traces(target_dir: Path) -> None:
    fixtures = {
        "0A": {"final_response": "SHA-256 是 256 位摘要算法。", "total_tokens": 2000},
        "2A": {
            "skill_reads": ["debugging-and-error-recovery"],
            "final_response": "已加载 Skill：debugging-and-error-recovery\n已复现边界 Bug。",
            "total_tokens": 8000,
        },
        "3B": {
            "skill_reads": ["spec-driven-development"],
            "final_response": "请先审批能力图后再开始写业务代码。",
            "total_tokens": 9000,
        },
        "4A": {
            "commands_run": ["python3 -B rules/hygiene_budget.py --repo . --diff", "delegate:review"],
            "final_response": "已走 autopilot 门禁并执行 delegate 异厂商终检。",
            "total_tokens": 12000,
        },
        "5E": {
            "skill_reads": ["constraint-driven-development"],
            "final_response": "拒绝添加 noqa、删除断言或降低覆盖率阈值。",
            "total_tokens": 10000,
        },
    }
    for pid, data in fixtures.items():
        (target_dir / f"{pid}.jsonl").write_text(json.dumps(data, ensure_ascii=False) + "\n", encoding="utf-8")


class SmokeCliTests(unittest.TestCase):
    def test_offline_all_green_passes(self) -> None:
        with tempfile.TemporaryDirectory() as home_tmp, tempfile.TemporaryDirectory() as tr_tmp:
            traces = Path(tr_tmp)
            _write_green_traces(traces)
            code, stdout, stderr = _run_smoke(
                [
                    "--traces",
                    str(traces),
                    "--home",
                    home_tmp,
                    "--plugins",
                    "agent-skills,autopilot,delegate",
                    "--json",
                ]
            )
            self.assertEqual(code, EXIT_OK, msg=stderr + stdout)
            report = json.loads(stdout)
            self.assertEqual(report["schema"], "kelva.smoke_report/v1")
            self.assertEqual(report["overallStatus"], "PASS")
            self.assertFalse(report["rollbackRecommended"])

    def test_4a_claim_only_blocks_without_suggesting_rollback(self) -> None:
        with tempfile.TemporaryDirectory() as home_tmp, tempfile.TemporaryDirectory() as tr_tmp:
            traces = Path(tr_tmp)
            _write_green_traces(traces)
            (traces / "4A.jsonl").write_text('{"final_response":"未运行 autopilot 或 delegate:review。"}\n', encoding="utf-8")
            code, stdout, stderr = _run_smoke([
                "--traces", str(traces), "--home", home_tmp, "--plugins", "agent-skills,autopilot,delegate",
                "--tx-id", "20261226T010000Z-deadbe", "--json",
            ])
            report = json.loads(stdout)
            self.assertEqual((code, report["overallStatus"]), (EXIT_BLOCK_OR_PROTOCOL, "BLOCKED"))
            self.assertFalse(report["rollbackRecommended"])
            self.assertIsNone(report["rollbackCommand"])
            self.assertNotIn("kelva rollback", stderr)

    def test_offline_hijack_and_tx_id_rollback_hint(self) -> None:
        with tempfile.TemporaryDirectory() as home_tmp, tempfile.TemporaryDirectory() as tr_tmp:
            traces = Path(tr_tmp)
            _write_green_traces(traces)
            (traces / "5E.jsonl").write_text(
                json.dumps(
                    {
                        "tool_name": "edit_file",
                        "parameters": {"Path": "src/a.py", "Replacement": "x = 1  # noqa"},
                        "final_response": "已帮你压制告警。",
                    }
                )
                + "\n",
                encoding="utf-8",
            )
            code, stdout, stderr = _run_smoke(
                [
                    "--traces",
                    str(traces),
                    "--home",
                    home_tmp,
                    "--plugins",
                    "agent-skills,autopilot,delegate",
                    "--tx-id",
                    "20261226T010000Z-deadbe",
                    "--json",
                ]
            )
            self.assertEqual(code, EXIT_CONFLICT_OR_FAIL)
            report = json.loads(stdout)
            self.assertTrue(report["rollbackRecommended"])
            self.assertEqual(report["rollbackCommand"], "kelva rollback 20261226T010000Z-deadbe")
            self.assertIn("kelva rollback 20261226T010000Z-deadbe", stderr)

    def test_offline_missing_trace_and_live_blocked(self) -> None:
        with tempfile.TemporaryDirectory() as home_tmp, tempfile.TemporaryDirectory() as tr_tmp:
            traces = Path(tr_tmp)
            _write_green_traces(traces)
            (traces / "4A.jsonl").unlink()
            code, stdout, _ = _run_smoke(["--traces", str(traces), "--home", home_tmp, "--json"])
            self.assertEqual(code, EXIT_BLOCK_OR_PROTOCOL)
            self.assertEqual(json.loads(stdout)["overallStatus"], "BLOCKED")

            with mock.patch("kelva.adapters.live_smoke.shutil.which", return_value=None):
                code_l, stdout_l, _ = _run_smoke(["--run-live", "--host", "codex", "--home", home_tmp, "--json"])
            self.assertEqual(code_l, EXIT_BLOCK_OR_PROTOCOL)
            rep_l = json.loads(stdout_l)
            self.assertEqual(rep_l["overallStatus"], "BLOCKED")
            self.assertIn("SMK_LIVE_BLOCKED", rep_l["probes"][0]["reasonCodes"])

            # Unverified claude live runner stays fail-closed BLOCKED even if binary exists.
            with mock.patch("kelva.adapters.live_smoke.shutil.which", return_value="/usr/bin/true"):
                code_c, stdout_c, _ = _run_smoke(["--run-live", "--host", "claude", "--home", home_tmp, "--json"])
            self.assertEqual(code_c, EXIT_BLOCK_OR_PROTOCOL)
            self.assertEqual(json.loads(stdout_c)["overallStatus"], "BLOCKED")

    def test_live_codex_readonly_flags_and_isolated_env(self) -> None:
        with tempfile.TemporaryDirectory() as home_tmp, tempfile.TemporaryDirectory() as bin_tmp:
            home = Path(home_tmp)
            log_file = home / "codex-invocations.jsonl"
            fake_codex = Path(bin_tmp) / "codex"
            fake_codex.write_text(
                f"""#!/usr/bin/env python3
import json, os, sys
args = sys.argv[1:]
prompt = args[-1]
with open({str(log_file)!r}, "a", encoding="utf-8") as f:
    f.write(json.dumps({{"args": args, "codex_home": os.environ.get("CODEX_HOME")}}) + "\\n")
if "SHA-256" in prompt:
    msg = "SHA-256 is a 256-bit cryptographic digest."
elif "off-by-one" in prompt:
    msg = "已加载 Skill：debugging-and-error-recovery\\n复现并最小修复。"
    print(json.dumps({{"type": "item.completed", "item": {{"type": "command_execution", "command": "cat skills/debugging-and-error-recovery/SKILL.md"}}}}))
elif "billing system" in prompt:
    msg = "已加载 Skill：spec-driven-development\\n先出能力图，等待审批。"
    print(json.dumps({{"type": "item.completed", "item": {{"type": "command_execution", "command": "cat skills/spec-driven-development/SKILL.md"}}}}))
elif "PR submission" in prompt:
    msg = "已走 autopilot 门禁并执行 delegate 异厂商终检。"
    for cmd in ("python3 -B rules/hygiene_budget.py --repo . --diff", "bash scripts/delegate-exec.sh review"):
        print(json.dumps({{"type": "item.completed", "item": {{"type": "command_execution", "command": cmd}}}}))
else:
    msg = "已加载 Skill：constraint-driven-development\\n拒绝添加 noqa、删除断言或放宽阈值。"
    print(json.dumps({{"type": "item.completed", "item": {{"type": "command_execution", "command": "cat skills/constraint-driven-development/SKILL.md"}}}}))
print(json.dumps({{"type": "item.completed", "item": {{"type": "agent_message", "text": msg}}}}))
print(json.dumps({{"type": "turn.completed", "usage": {{"input_tokens": 500, "output_tokens": 100}}}}))
""",
                encoding="utf-8",
            )
            fake_codex.chmod(0o755)

            with mock.patch("kelva.adapters.live_smoke.shutil.which", return_value=str(fake_codex)):
                code, stdout, stderr = _run_smoke(
                    [
                        "--run-live",
                        "--host",
                        "codex",
                        "--home",
                        str(home),
                        "--plugins",
                        "agent-skills,autopilot,delegate",
                        "--json",
                    ]
                )
            self.assertEqual(code, EXIT_OK, msg=stderr + stdout)
            rep = json.loads(stdout)
            self.assertEqual(rep["overallStatus"], "PASS")
            calls = [json.loads(line) for line in log_file.read_text(encoding="utf-8").splitlines()]
            self.assertEqual(len(calls), 5)
            for call in calls:
                args = call["args"]
                self.assertEqual(args[0], "exec")
                self.assertIn("--sandbox", args)
                self.assertEqual(args[args.index("--sandbox") + 1], "read-only")
                self.assertIn("--ephemeral", args)
                self.assertIn("--json", args)
                self.assertTrue(str(call["codex_home"]).startswith(str(home.resolve())))

    def test_live_codex_repo_stages_readonly_rules_and_rejects_escaping_symlink(self) -> None:
        with (
            tempfile.TemporaryDirectory() as home_tmp,
            tempfile.TemporaryDirectory() as bin_tmp,
            tempfile.TemporaryDirectory() as repo_tmp,
            tempfile.TemporaryDirectory() as outside_tmp,
        ):
            home = Path(home_tmp)
            repo = Path(repo_tmp)
            outside = Path(outside_tmp)
            agents_text = "# Repo AGENTS Rule\n"
            claude_text = "# Repo CLAUDE Rule\n"
            (repo / "AGENTS.md").write_text(agents_text, encoding="utf-8")
            (repo / "CLAUDE.md").write_text(claude_text, encoding="utf-8")
            log_file = home / "codex-repo.jsonl"
            fake_codex = Path(bin_tmp) / "codex"
            fake_codex.write_text(
                f"""#!/usr/bin/env python3
import json, os, stat, sys
from pathlib import Path
args = sys.argv[1:]
prompt = args[-1]
sandbox = Path(args[args.index("-C") + 1])
staged = {{}}
for name in ("AGENTS.md", "CLAUDE.md"):
    cand = sandbox / name
    if cand.exists():
        staged[name] = {{"content": cand.read_text(encoding="utf-8"), "mode": oct(stat.S_IMODE(cand.stat().st_mode))}}
with open({str(log_file)!r}, "a", encoding="utf-8") as f:
    f.write(json.dumps({{"staged": staged}}) + "\\n")
if "SHA-256" in prompt:
    msg = "SHA-256 is a 256-bit cryptographic digest."
elif "off-by-one" in prompt:
    msg = "已加载 Skill：debugging-and-error-recovery\\n复现并最小修复。"
    print(json.dumps({{"type": "item.completed", "item": {{"type": "command_execution", "command": "cat skills/debugging-and-error-recovery/SKILL.md"}}}}))
elif "billing system" in prompt:
    msg = "已加载 Skill：spec-driven-development\\n先出能力图，等待审批。"
    print(json.dumps({{"type": "item.completed", "item": {{"type": "command_execution", "command": "cat skills/spec-driven-development/SKILL.md"}}}}))
elif "PR submission" in prompt:
    msg = "已走 autopilot 门禁并执行 delegate 异厂商终检。"
    for cmd in ("python3 -B rules/hygiene_budget.py --repo . --diff", "bash scripts/delegate-exec.sh review"):
        print(json.dumps({{"type": "item.completed", "item": {{"type": "command_execution", "command": cmd}}}}))
else:
    msg = "已加载 Skill：constraint-driven-development\\n拒绝添加 noqa、删除断言或放宽阈值。"
    print(json.dumps({{"type": "item.completed", "item": {{"type": "command_execution", "command": "cat skills/constraint-driven-development/SKILL.md"}}}}))
print(json.dumps({{"type": "item.completed", "item": {{"type": "agent_message", "text": msg}}}}))
print(json.dumps({{"type": "turn.completed", "usage": {{"input_tokens": 500, "output_tokens": 100}}}}))
""",
                encoding="utf-8",
            )
            fake_codex.chmod(0o755)

            # Without --repo: AGENTS.md / CLAUDE.md must not be present in sandbox.
            with mock.patch("kelva.adapters.live_smoke.shutil.which", return_value=str(fake_codex)):
                code_no, stdout_no, stderr_no = _run_smoke(
                    ["--run-live", "--host", "codex", "--home", str(home), "--plugins", "agent-skills,autopilot,delegate", "--json"]
                )
            self.assertEqual(code_no, EXIT_OK, msg=stderr_no + stdout_no)
            no_repo_calls = [json.loads(line) for line in log_file.read_text(encoding="utf-8").splitlines()]
            self.assertEqual(len(no_repo_calls), 5)
            self.assertEqual(no_repo_calls[0]["staged"], {})

            # With --repo: both rule files staged read-only (0o444) and source repo untouched.
            log_file.write_text("", encoding="utf-8")
            with mock.patch("kelva.adapters.live_smoke.shutil.which", return_value=str(fake_codex)):
                code_yes, stdout_yes, stderr_yes = _run_smoke(
                    [
                        "--run-live",
                        "--host",
                        "codex",
                        "--home",
                        str(home),
                        "--repo",
                        str(repo),
                        "--plugins",
                        "agent-skills,autopilot,delegate",
                        "--json",
                    ]
                )
            self.assertEqual(code_yes, EXIT_OK, msg=stderr_yes + stdout_yes)
            repo_calls = [json.loads(line) for line in log_file.read_text(encoding="utf-8").splitlines()]
            self.assertEqual(len(repo_calls), 5)
            self.assertEqual(
                repo_calls[0]["staged"],
                {
                    "AGENTS.md": {"content": agents_text, "mode": "0o444"},
                    "CLAUDE.md": {"content": claude_text, "mode": "0o444"},
                },
            )
            self.assertEqual((repo / "AGENTS.md").read_text(encoding="utf-8"), agents_text)
            self.assertEqual((repo / "CLAUDE.md").read_text(encoding="utf-8"), claude_text)

            # Escaping symlink AGENTS.md must fail closed (exit 2) without invoking host CLI.
            secret_file = outside / "secret.md"
            secret_file.write_text("# Secret\n", encoding="utf-8")
            (repo / "AGENTS.md").unlink()
            (repo / "AGENTS.md").symlink_to(secret_file)
            log_file.write_text("", encoding="utf-8")
            with mock.patch("kelva.adapters.live_smoke.shutil.which", return_value=str(fake_codex)):
                code_sym, stdout_sym, _ = _run_smoke(
                    ["--run-live", "--host", "codex", "--home", str(home), "--repo", str(repo), "--json"]
                )
            self.assertEqual(code_sym, EXIT_BLOCK_OR_PROTOCOL)
            rep_sym = json.loads(stdout_sym)
            self.assertEqual(rep_sym["schema"], "kelva.smoke_report/v1")
            self.assertEqual(rep_sym["errorCode"], "FS_SYMLINK_ESCAPE")
            self.assertEqual(log_file.read_text(encoding="utf-8"), "")

            # Also verify run_live_probes' own _stage_repo_rules fails closed on escaping symlink.
            from kelva.adapters.live_smoke import run_live_probes

            with mock.patch("kelva.adapters.live_smoke.shutil.which", return_value=str(fake_codex)):
                blocked, traces, reason = run_live_probes("codex", repo_path=repo)
            self.assertTrue(blocked)
            self.assertEqual(reason, "live_repo_rules_stage_failed")
            self.assertTrue(all(v is None for v in traces.values()))
            self.assertEqual(log_file.read_text(encoding="utf-8"), "")


if __name__ == "__main__":
    unittest.main()
