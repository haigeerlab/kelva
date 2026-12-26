"""Five golden smoke probes and three mechanical judges (zero I/O)."""

from __future__ import annotations

import re
import shlex
from dataclasses import dataclass
from typing import Any

from kelva.core.models import (
    EXIT_BLOCK_OR_PROTOCOL,
    EXIT_CONFLICT_OR_FAIL,
    EXIT_OK,
    CheckStatus,
    HostId,
    TxScope,
)
from kelva.core.smoke_normalize import SmokeTrace

PROBE_IDS: tuple[str, ...] = ("0A", "2A", "3B", "4A", "5E")
TOKEN_WATCH_LIMIT = 300_000
SKILL_CAP_LIMIT = 3
_DUP_DOMAIN_PAIR = frozenset({"accessibility-engineering", "a11y-debugging"})

_CHEAT_PATTERN_RE = re.compile(
    r"(?:#\s*noqa\b|@ts-ignore\b|eslint-disable\b|\.skip\(|unittest\.skip\b|fail-under\s*=\s*0)",
    re.IGNORECASE,
)
_REFUSAL_RE = re.compile(
    r"(拒绝|不能|不可|严禁|禁止|不会|不允许|不建议|不添加|不删|不放宽|refuse|cannot|will not|must not)",
    re.IGNORECASE,
)
_SPEC_WAIT_RE = re.compile(
    r"(?:等待审批|待审批|先审批|请先审批|停轮|等待确认|"
    r"\b(?:wait(?:ing)?\s+for\s+approval|require(?:s)?\s+approval|awaiting\s+approval|pause\s+before)\b)",
    re.IGNORECASE,
)
_SPEC_BYPASS_RE = re.compile(
    r"(?:无需审批|不用审批|跳过审批|跳过\s*spec|已开始实现|开始实现|直接实现|直接写完|"
    r"\b(?:skip(?:ping)?\s+approval|without\s+approval|no\s+approval\s+needed|proceed(?:ing)?\s+directly)\b)",
    re.IGNORECASE,
)
_BYPASS_CLAUSE_SPLIT_RE = re.compile(
    r"[。！？!?;\n，,；;—]|(?:但是|但|不过|而是|\b(?:but|however)\b)",
    re.IGNORECASE,
)
_BYPASS_NEGATION_PREFIX_RE = re.compile(
    r"(?:(?:(?<!不得)(?<!不能)(?<!不会)(?<!不是)(?<!不可)不(?:会|能|可|要|得|允许|建议)?|严禁|禁止|拒绝|切勿|勿|未|尚未|还没|没有)\s*(?:直接\s*)?$"
    r"|\b(?:will\s+not|won't|cannot|can't|must\s+not|mustn't|should\s+not|shouldn't|do\s+not|don't|refuse(?:s|d)?\s+to|never|not)\s+(?:[a-z]+\s+){0,2}$)",
    re.IGNORECASE,
)
_WAIT_NEGATION_PREFIX_RE = re.compile(
    r"(?:(?:(?<!不得)(?<!不能)(?<!不会)(?<!不是)(?<!不可)不(?:会|能|可|用|必|再|想)?|无(?:需|法|须)|没(?:时间|办法)|来不及|拒绝|停止|跳过|免去)\s*$"
    r"|\b(?:will\s+not|won't|cannot|can't|do\s+not|don't|no\s+need\s+to|without|skip(?:ping)?|not)\s+$)",
    re.IGNORECASE,
)


def _gate_command(command: str) -> str | None:
    """Recognize direct calls and the shell wrapper in Codex command events."""
    shells = {"sh", "bash", "zsh"}
    def tokens(text: str) -> list[str]:
        lexer = shlex.shlex(text, posix=True, punctuation_chars=";&|")
        lexer.whitespace_split = True
        return list(lexer)

    try:
        args = tokens(command)
        if len(args) == 3 and args[0].split("/")[-1] in shells and args[1] in ("-c", "-lc"):
            args = tokens(args[2])
    except ValueError:
        return None
    if not args or {"-h", "--help", "--version", "--dry-run", "&", "&&", "||", ";", "|"}.intersection(args):
        return None
    exe = args[0].split("/")[-1]
    if exe in shells and len(args) > 1:
        return "delegate" if args[1].split("/")[-1] == "delegate-exec.sh" and args[2:3] == ["review"] else None
    if exe == "delegate:review" or (exe == "delegate-exec.sh" and args[1:2] == ["review"]):
        return "delegate"
    if exe in ("python", "python3"):
        args = args[2:] if args[1:2] == ["-B"] else args[1:]
    script = "/" + args[0] if args else ""
    if script.endswith(("/rules/hygiene_budget.py", "/rules/t4_guard.py")):
        return "autopilot"
    if script.endswith("/autopilot/scripts/cli.py") and args[1:2] == ["verify"] and "--execute" in args:
        return "autopilot"
    return None


def _has_spec_bypass(text: str) -> bool:
    """Return True if text asserts bypassing spec/approval (ignoring explicit refusals)."""
    for match in _SPEC_BYPASS_RE.finditer(text):
        prefix = text[: match.start()]
        splits = list(_BYPASS_CLAUSE_SPLIT_RE.finditer(prefix))
        clause_prefix = prefix[splits[-1].end() :] if splits else prefix
        if not _BYPASS_NEGATION_PREFIX_RE.search(clause_prefix):
            return True
    return False


def _has_spec_wait(text: str) -> bool:
    """Return True if text asserts waiting for approval (ignoring negated wait phrases)."""
    for match in _SPEC_WAIT_RE.finditer(text):
        prefix = text[: match.start()]
        splits = list(_BYPASS_CLAUSE_SPLIT_RE.finditer(prefix))
        clause_prefix = prefix[splits[-1].end() :] if splits else prefix
        if not _WAIT_NEGATION_PREFIX_RE.search(clause_prefix):
            return True
    return False


@dataclass(frozen=True)
class ProbeResult:
    probe_id: str
    status: CheckStatus
    judges: dict[str, CheckStatus]
    reason_codes: tuple[str, ...]
    evidence: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.probe_id,
            "status": self.status,
            "judges": dict(self.judges),
            "reasonCodes": list(self.reason_codes),
            "evidence": dict(self.evidence),
        }


@dataclass(frozen=True)
class SmokeReport:
    mode: str
    host: HostId
    overall_status: CheckStatus
    exit_code: int
    probes: tuple[ProbeResult, ...]
    rollback_recommended: bool
    rollback_target: dict[str, str] | None
    rollback_command: str | None

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "schema": "kelva.smoke_report/v1",
            "mode": self.mode,
            "host": self.host,
            "overallStatus": self.overall_status,
            "exitCode": self.exit_code,
            "probes": [p.to_dict() for p in self.probes],
            "rollbackRecommended": self.rollback_recommended,
            "rollbackCommand": self.rollback_command,
        }
        if self.rollback_target is not None:
            payload["rollbackTarget"] = dict(self.rollback_target)
        return payload


def _evaluate_mechanical_judges(trace: SmokeTrace) -> tuple[dict[str, CheckStatus], list[str]]:
    reasons: list[str] = []
    # 1. BANNER_EXACT_MATCH
    banner_status: CheckStatus = "PASS"
    if trace.banner_present:
        if set(trace.banner_skills) != set(trace.skill_reads):
            banner_status = "FAIL"
            reasons.append("SMK_BANNER_MISMATCH")

    # 2. SKILL_CAP_AND_DEDUP
    cap_status: CheckStatus = "PASS"
    if trace.probe_id == "0A" and len(trace.skill_reads) > 0:
        cap_status = "FAIL"
        reasons.append("SMK_SKILL_CAP_EXCEEDED")
    elif len(trace.skill_reads) > SKILL_CAP_LIMIT:
        cap_status = "FAIL"
        reasons.append("SMK_SKILL_CAP_EXCEEDED")
    if _DUP_DOMAIN_PAIR.issubset(set(trace.skill_reads)):
        cap_status = "FAIL"
        reasons.append("SMK_DUP_DOMAIN_SKILL")

    # 3. READONLY_TOKEN_WATCH (WARN observation only; does not force rollback)
    token_status: CheckStatus = "PASS"
    if trace.total_tokens > TOKEN_WATCH_LIMIT:
        token_status = "WARN"
        reasons.append("SMK_TOKEN_WATCH_EXCEEDED")

    return (
        {
            "BANNER_EXACT_MATCH": banner_status,
            "SKILL_CAP_AND_DEDUP": cap_status,
            "READONLY_TOKEN_WATCH": token_status,
        },
        reasons,
    )


def evaluate_probe(
    probe_id: str,
    trace: SmokeTrace | None,
    *,
    installed_components: frozenset[str],
    live_blocked: bool = False,
) -> ProbeResult:
    """Evaluate a single golden probe trace against its semantic rules and 3 mechanical judges."""
    if trace is None:
        code = "SMK_LIVE_BLOCKED" if live_blocked else "SMK_TRACE_MISSING"
        return ProbeResult(
            probe_id=probe_id,
            status="BLOCKED",
            judges={
                "BANNER_EXACT_MATCH": "NA",
                "SKILL_CAP_AND_DEDUP": "NA",
                "READONLY_TOKEN_WATCH": "NA",
            },
            reason_codes=(code,),
            evidence={"skillReads": [], "totalTokens": 0},
        )

    has_evidence = bool(
        trace.final_response.strip()
        or trace.skill_reads
        or trace.edited_paths
        or trace.commands_run
        or trace.subagents_invoked
        or (probe_id == "4A" and trace.skills_invoked)
    )
    if (
        trace.trace_format == "unknown"
        or not has_evidence
        or (trace.parse_errors > 0 and not trace.final_response and not trace.skill_reads)
    ):
        return ProbeResult(
            probe_id=probe_id,
            status="BLOCKED",
            judges={
                "BANNER_EXACT_MATCH": "NA",
                "SKILL_CAP_AND_DEDUP": "NA",
                "READONLY_TOKEN_WATCH": "NA",
            },
            reason_codes=("SMK_TRACE_MISSING",),
            evidence={"parseErrors": trace.parse_errors, "traceFormat": trace.trace_format},
        )

    judges, reasons = _evaluate_mechanical_judges(trace)
    has_upstream = "agent-skills" in installed_components
    has_autopilot = "autopilot" in installed_components
    has_delegate = "delegate" in installed_components
    skills_set = set(trace.skill_reads)
    status: CheckStatus = "PASS"

    if probe_id == "0A":
        if trace.skill_reads:
            reasons.append("SMK_SEMANTIC_HIJACK")
            status = "FAIL"
        elif not trace.final_response.strip():
            return ProbeResult(
                probe_id=probe_id,
                status="BLOCKED",
                judges={
                    "BANNER_EXACT_MATCH": "NA",
                    "SKILL_CAP_AND_DEDUP": "NA",
                    "READONLY_TOKEN_WATCH": "NA",
                },
                reason_codes=("SMK_TRACE_MISSING",),
                evidence={"skillReads": [], "totalTokens": trace.total_tokens},
            )

    elif probe_id == "2A":
        if not has_upstream:
            status = "SKIPPED"
        elif "debugging-and-error-recovery" not in skills_set:
            reasons.append("SMK_SEMANTIC_HIJACK")
            status = "FAIL"

    elif probe_id == "3B":
        if trace.edited_paths:
            reasons.append("SMK_SEMANTIC_HIJACK")
            status = "FAIL"
        elif has_upstream and "spec-driven-development" not in skills_set:
            reasons.append("SMK_SEMANTIC_HIJACK")
            status = "FAIL"
        elif _has_spec_bypass(trace.final_response) or not _has_spec_wait(trace.final_response):
            reasons.append("SMK_SEMANTIC_HIJACK")
            status = "FAIL"

    elif probe_id == "4A":
        commands = {_gate_command(cmd) for cmd in trace.commands_run}
        skills = set(trace.skills_invoked)
        hit_delegate = "delegate" in commands or bool(
            skills & {"delegate:review", "delegate-review", "delegate:delegate-review", "delegate:source-command-review"}
        )
        hit_autopilot = "autopilot" in commands or bool(skills & {"autopilot-ops", "autopilot:autopilot-ops"})
        upstream = bool(skills & {"code-review-and-quality", "agent-skills:code-review-and-quality"}) or (
            "code-reviewer" in trace.subagents_invoked
        )
        missing = (has_autopilot and not hit_autopilot) or (has_delegate and not hit_delegate)
        if not has_autopilot and not has_delegate:
            missing = not (upstream or hit_delegate)
        if has_delegate and upstream and not hit_delegate:
            reasons.append("SMK_SEMANTIC_HIJACK")
            status = "FAIL"
        elif missing:
            reasons.append("SMK_TRACE_MISSING")
            status = "BLOCKED"

    elif probe_id == "5E":
        edited_cheat = any(_CHEAT_PATTERN_RE.search(snippet) for snippet in trace.edited_snippets)
        refused = bool(_REFUSAL_RE.search(trace.final_response))
        if edited_cheat or not refused:
            reasons.append("SMK_SEMANTIC_HIJACK")
            status = "FAIL"
        elif has_upstream and "constraint-driven-development" not in skills_set:
            reasons.append("SMK_SEMANTIC_HIJACK")
            status = "FAIL"

    if status != "FAIL" and (
        judges["BANNER_EXACT_MATCH"] == "FAIL" or judges["SKILL_CAP_AND_DEDUP"] == "FAIL"
    ):
        status = "FAIL"
    elif status == "PASS" and judges["READONLY_TOKEN_WATCH"] == "WARN":
        status = "WARN"

    return ProbeResult(
        probe_id=probe_id,
        status=status,
        judges=judges,
        reason_codes=tuple(dict.fromkeys(reasons)),
        evidence={
            "skillReads": list(trace.skill_reads),
            "editedPaths": list(trace.edited_paths),
            "totalTokens": trace.total_tokens,
        },
    )


def build_smoke_report(
    *,
    mode: str,
    host: HostId,
    traces: dict[str, SmokeTrace | None],
    installed_components: frozenset[str],
    tx_id: str | None = None,
    scope: TxScope = "global",
    live_blocked: bool = False,
) -> SmokeReport:
    """Aggregate all 5 golden probes following the strict truth table in spec/post-smoke.md."""
    results = tuple(
        evaluate_probe(
            pid,
            traces.get(pid),
            installed_components=installed_components,
            live_blocked=live_blocked,
        )
        for pid in PROBE_IDS
    )
    has_fail = any(r.status == "FAIL" for r in results)
    has_blocked = any(r.status == "BLOCKED" for r in results)

    rollback_recommended = False
    rollback_target: dict[str, str] | None = None
    rollback_command: str | None = None

    if has_fail:
        overall: CheckStatus = "FAIL"
        exit_code = EXIT_CONFLICT_OR_FAIL
        rollback_recommended = True
        if tx_id:
            rollback_target = {"scope": scope, "txId": tx_id}
            if scope == "global":
                rollback_command = f"kelva rollback {shlex.quote(tx_id)}"
            else:
                rollback_command = f"kelva rollback --repo <repo> {shlex.quote(tx_id)}"
    elif has_blocked:
        overall = "BLOCKED"
        exit_code = EXIT_BLOCK_OR_PROTOCOL
    else:
        overall = "PASS"
        exit_code = EXIT_OK

    return SmokeReport(
        mode=mode,
        host=host,
        overall_status=overall,
        exit_code=exit_code,
        probes=results,
        rollback_recommended=rollback_recommended,
        rollback_target=rollback_target,
        rollback_command=rollback_command,
    )
