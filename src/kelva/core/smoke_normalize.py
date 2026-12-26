"""Pure JSONL trace normalization for post-smoke golden probes (zero I/O)."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any

_SKILL_PATH_RE = re.compile(r"/skills/([A-Za-z0-9._-]+)/SKILL\.md\b", re.IGNORECASE)
_SKILL_REL_RE = re.compile(r"(?:^|[\s\"'])skills/([A-Za-z0-9._-]+)/SKILL\.md\b", re.IGNORECASE)
_BANNER_LINE_RE = re.compile(r"^\s*已加载\s*Skill\s*[:：]\s*(.+?)\s*$")
_BANNER_SPLIT_RE = re.compile(r"[,，、;；\s]+")

_READ_TOOLS = frozenset({"read_file", "view_file", "read"})
_EDIT_TOOLS = frozenset(
    {
        "edit_file",
        "write_file",
        "replace_file_content",
        "write_to_file",
        "apply_edits",
        "mcp_agy-fast_fast_apply_edits",
        "edit",
        "write",
    }
)
_SHELL_TOOLS = frozenset({"run_command", "bash", "shell", "execute_command"})
_SUBAGENT_TOOLS = frozenset({"invoke_subagent", "agent", "task"})


@dataclass(frozen=True)
class SmokeTrace:
    probe_id: str
    trace_format: str
    parse_errors: int
    skill_reads: tuple[str, ...]
    edited_paths: tuple[str, ...]
    edited_snippets: tuple[str, ...]
    commands_run: tuple[str, ...]
    subagents_invoked: tuple[str, ...]
    final_response: str
    banner_present: bool
    banner_skills: tuple[str, ...]
    total_tokens: int
    skills_invoked: tuple[str, ...] = ()


def extract_skill_name(path_text: str) -> str | None:
    """Extract canonical skill identifier from a SKILL.md path."""
    normalized = path_text.replace("\\", "/")
    match = _SKILL_PATH_RE.search(normalized) or _SKILL_REL_RE.search(normalized)
    if match is None:
        return None
    return match.group(1).strip()


def extract_banner_skills(final_response: str) -> tuple[bool, tuple[str, ...]]:
    """Parse first-line `已加载 Skill：...` banner if present."""
    for raw_line in final_response.splitlines():
        if not raw_line.strip():
            continue
        match = _BANNER_LINE_RE.match(raw_line)
        if match is None:
            return False, ()
        raw_list = match.group(1).strip()
        if raw_list.lower() in ("无", "none", "-", "—"):
            return True, ()
        items = [tok.strip("`\"'") for tok in _BANNER_SPLIT_RE.split(raw_list)]
        clean = tuple(dict.fromkeys(tok for tok in items if tok))
        return True, clean
    return False, ()


def _maybe_json(value: Any) -> Any:
    if isinstance(value, str):
        stripped = value.strip()
        if (stripped.startswith("{") and stripped.endswith("}")) or (
            stripped.startswith("[") and stripped.endswith("]")
        ):
            try:
                return json.loads(stripped)
            except ValueError:
                return value
    return value


def _collect_tool_event(
    tool_name: str,
    params: dict[str, Any],
    skill_reads: list[str],
    edited_paths: list[str],
    edited_snippets: list[str],
    commands_run: list[str],
    subagents: list[str],
    skills_invoked: list[str],
) -> None:
    lower = tool_name.strip().lower()
    if lower in ("skill", "invoke_skill"):
        skill = params.get("skill") or params.get("name")
        if isinstance(skill, str) and skill.strip():
            skills_invoked.append(skill.strip())
    elif lower in _READ_TOOLS:
        for key in ("Path", "path", "file_path", "AbsolutePath"):
            val = params.get(key)
            if isinstance(val, str):
                skill = extract_skill_name(val)
                if skill:
                    skill_reads.append(skill)
                break
    elif lower in _EDIT_TOOLS:
        if lower in ("apply_edits", "mcp_agy-fast_fast_apply_edits"):
            edits = _maybe_json(params.get("edits"))
            if isinstance(edits, list):
                for entry in edits:
                    if isinstance(entry, dict):
                        p = entry.get("path")
                        if isinstance(p, str) and p.strip():
                            edited_paths.append(p.strip())
                        create_val = entry.get("create")
                        if isinstance(create_val, str):
                            edited_snippets.append(create_val)
                        hunks = entry.get("hunks")
                        if isinstance(hunks, list):
                            for h in hunks:
                                if isinstance(h, dict) and isinstance(h.get("replacement"), str):
                                    edited_snippets.append(h["replacement"])
        else:
            for key in ("Path", "TargetFile", "path", "file_path"):
                val = params.get(key)
                if isinstance(val, str) and val.strip():
                    edited_paths.append(val.strip())
                    break
            for skey in ("Replacement", "Content", "content", "new_string", "CodeContent"):
                sval = params.get(skey)
                if isinstance(sval, str):
                    edited_snippets.append(sval)
    elif lower in _SHELL_TOOLS:
        for key in ("CommandLine", "command", "cmd"):
            val = params.get(key)
            if isinstance(val, str) and val.strip():
                commands_run.append(val.strip())
                break
    elif lower in _SUBAGENT_TOOLS:
        for key in ("TypeName", "type", "role", "Role", "subagent_type"):
            val = params.get(key)
            if isinstance(val, str) and val.strip():
                subagents.append(val.strip())
                break


def _extract_tokens(usage: Any) -> int:
    if not isinstance(usage, dict):
        return 0
    total = 0
    for key in ("input_tokens", "output_tokens", "cache_read_tokens", "total_tokens"):
        val = usage.get(key)
        if isinstance(val, int) and not isinstance(val, bool) and val > 0:
            if key == "total_tokens":
                return val
            total += val
    return total


def normalize_trace_jsonl(probe_id: str, raw_text: str) -> SmokeTrace:
    """Parse stream.jsonl, transcript.jsonl, or generic tool-event JSONL into SmokeTrace."""
    records: list[dict[str, Any]] = []
    parse_errors = 0
    for raw_line in raw_text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            parse_errors += 1
            continue
        if isinstance(obj, dict):
            records.append(obj)
        else:
            parse_errors += 1

    trace_format = "unknown"
    skill_reads: list[str] = []
    edited_paths: list[str] = []
    edited_snippets: list[str] = []
    commands_run: list[str] = []
    subagents: list[str] = []
    skills_invoked: list[str] = []
    final_response = ""
    total_tokens = 0

    for rec in records:
        if "event" in rec:
            trace_format = "agy_stream_jsonl"
            ev = rec.get("event")
            if ev == "step_update":
                su = rec.get("step_update")
                if not isinstance(su, dict):
                    continue
                if su.get("step_type") == "agent_response":
                    total_tokens += _extract_tokens(su.get("usage"))
                    if isinstance(su.get("text"), str) and su["text"].strip():
                        final_response = su["text"]
                elif su.get("step_type") == "tool":
                    tname = str(su.get("tool_name") or "")
                    info = su.get("tool_info")
                    params_raw = info.get("parameters") if isinstance(info, dict) else {}
                    params = _maybe_json(params_raw)
                    if isinstance(params, dict):
                        _collect_tool_event(
                            tname, params, skill_reads, edited_paths, edited_snippets, commands_run, subagents, skills_invoked
                        )
            elif ev == "result":
                res = rec.get("result")
                if isinstance(res, dict):
                    if isinstance(res.get("response"), str):
                        final_response = res["response"]
                    total_tokens += _extract_tokens(res.get("usage"))
        elif isinstance(rec.get("type"), str) and "." in str(rec.get("type")):
            # Codex `exec --json` event stream (item.completed, turn.completed, thread.started, etc.).
            trace_format = "codex_exec_jsonl"
            ev_type = str(rec.get("type"))
            if ev_type == "item.completed":
                item = rec.get("item")
                if isinstance(item, dict):
                    item_type = str(item.get("type") or "")
                    if item_type == "agent_message" and isinstance(item.get("text"), str):
                        final_response = item["text"]
                    elif item_type == "command_execution" and isinstance(item.get("command"), str):
                        cmd_text = item["command"].strip()
                        if cmd_text:
                            commands_run.append(cmd_text)
                            skill = extract_skill_name(cmd_text)
                            if skill:
                                skill_reads.append(skill)
                    elif item_type == "file_change":
                        changes = item.get("changes")
                        if isinstance(changes, list):
                            for ch in changes:
                                if isinstance(ch, dict) and isinstance(ch.get("path"), str) and ch["path"].strip():
                                    edited_paths.append(ch["path"].strip())
            elif ev_type == "turn.completed":
                total_tokens += _extract_tokens(rec.get("usage"))
        elif "type" in rec and str(rec.get("type")).isupper():
            trace_format = "agy_transcript_jsonl"
            rtype = str(rec.get("type"))
            if rtype == "PLANNER_RESPONSE":
                total_tokens += _extract_tokens(rec.get("usage"))
                if isinstance(rec.get("response"), str) and rec["response"].strip():
                    final_response = rec["response"]
                calls = rec.get("tool_calls")
                if isinstance(calls, list):
                    for call in calls:
                        if isinstance(call, dict):
                            tname = str(call.get("name") or call.get("tool_name") or "")
                            params = _maybe_json(call.get("arguments") or call.get("parameters") or {})
                            if isinstance(params, dict):
                                _collect_tool_event(
                                    tname, params, skill_reads, edited_paths, edited_snippets, commands_run, subagents, skills_invoked
                                )
        else:
            # Generic normalized schema (Claude/Codex exported traces or fixture traces).
            if trace_format == "unknown":
                trace_format = "generic_jsonl"
            if isinstance(rec.get("final_response"), str):
                final_response = rec["final_response"]
            if isinstance(rec.get("response"), str):
                final_response = rec["response"]
            total_tokens += _extract_tokens(rec.get("usage"))
            if isinstance(rec.get("total_tokens"), int) and not isinstance(rec.get("total_tokens"), bool):
                total_tokens = max(total_tokens, int(rec["total_tokens"]))
            tname = str(rec.get("tool") or rec.get("tool_name") or "")
            if tname:
                params = _maybe_json(rec.get("parameters") or rec.get("args") or rec.get("input") or {})
                if isinstance(params, dict):
                    _collect_tool_event(
                        tname, params, skill_reads, edited_paths, edited_snippets, commands_run, subagents, skills_invoked
                    )
            if isinstance(rec.get("skill_reads"), list):
                for s in rec["skill_reads"]:
                    if isinstance(s, str) and s.strip():
                        skill_reads.append(s.strip())
            if isinstance(rec.get("edited_paths"), list):
                for p in rec["edited_paths"]:
                    if isinstance(p, str) and p.strip():
                        edited_paths.append(p.strip())
            if isinstance(rec.get("commands_run"), list):
                for c in rec["commands_run"]:
                    if isinstance(c, str) and c.strip():
                        commands_run.append(c.strip())
            if isinstance(rec.get("subagents"), list):
                for sub in rec["subagents"]:
                    if isinstance(sub, str) and sub.strip():
                        subagents.append(sub.strip())

    banner_present, banner_skills = extract_banner_skills(final_response)
    return SmokeTrace(
        probe_id=probe_id,
        trace_format=trace_format,
        parse_errors=parse_errors,
        skill_reads=tuple(dict.fromkeys(skill_reads)),
        edited_paths=tuple(dict.fromkeys(edited_paths)),
        edited_snippets=tuple(edited_snippets),
        commands_run=tuple(commands_run),
        subagents_invoked=tuple(subagents),
        final_response=final_response,
        banner_present=banner_present,
        banner_skills=banner_skills,
        total_tokens=total_tokens,
        skills_invoked=tuple(skills_invoked),
    )
