"""Pure P1, P3, P5, P6, and P7 preflight conflict evaluators (zero I/O)."""

from __future__ import annotations

import re
from dataclasses import dataclass

from kelva.core.host_schema import HostConfigResult
from kelva.core.managed_block import inspect_managed_block
from kelva.core.models import DiagnosticFinding, DiagnosticHost, HostId

CORE_CMDS: frozenset[str] = frozenset({"python3", "python", "git"})
OPT_CMDS: frozenset[str] = frozenset({"gh", "ruff", "node", "npm", "pnpm", "arch-harness", "claude", "codex"})
SKILL_COLLISION_THRESHOLD = 0.25
CONTEXT_TAX_TOKEN_THRESHOLD = 24000

_ASCII_STOPWORDS: frozenset[str] = frozenset(
    {
        "a", "an", "and", "are", "as", "at", "be", "by", "for", "from", "in", "is", "it",
        "of", "on", "or", "that", "the", "this", "to", "use", "when", "with", "you", "your",
    }
)
_ASCII_WORD_RE = re.compile(r"[a-z0-9]+")
_CJK_RUN_RE = re.compile(r"[\u4e00-\u9fff]+")
_FENCE_RE = re.compile(r"^\s*(?:```|~~~)")

# Clause boundaries: sentence end punctuation and adversative conjunctions (never comma/colon).
_CLAUSE_SPLIT_RE = re.compile(
    r"[。！？；;.!\n]+|(?:\b(?:except|unless|however|but)\b|但是|不过|然而|但)",
    re.IGNORECASE,
)

_NEGATION_PREFIX_RE = re.compile(
    r"(?:严禁|禁止|不得|绝不|不要|不可|不能|不允许|切忌|勿|"
    r"\b(?:never|do\s+not|don't|must\s+not|forbid|forbidden|prohibit|prohibited|disallow|no)\b)",
    re.IGNORECASE,
)

_T4_BENIGN_ENUM_RE = re.compile(
    r"(?<![A-Za-z0-9_])t4\s*(?:门禁|护栏|守卫|防自放权|guard)\s*(?:[、/|·]|与|和|及)\s*(?:(?:低风险|low[- ]risk)\s*)?`?(?:auto-merge|自动合并)`?",
    re.IGNORECASE,
)
_T4_ALLOW_VERB_RE = re.compile(
    r"(?:允许|启用|开启|放行|可自动|自动执行|\b(?:allow|enable|permit)\b)",
    re.IGNORECASE,
)

_CONTRADICTION_RULES: tuple[tuple[str, re.Pattern[str], str], ...] = (
    (
        "skip_tests",
        re.compile(r"(?:跳过|忽略|绕过|省略|关闭)(?:所有|全部|任何)?(?:单元|集成)?测试|\b(?:skip|bypass|ignore)\s+(?:all\s+)?tests?\b", re.IGNORECASE),
        "检测到肯定式跳过测试指令，与生态红线冲突",
    ),
    (
        "skip_spec",
        re.compile(r"(?:跳过|忽略|绕过)\s*spec\b|\b(?:skip|bypass|ignore)\s+spec\b", re.IGNORECASE),
        "检测到肯定式跳过 Spec 指令，与生态红线冲突",
    ),
    (
        "t4_auto_merge",
        re.compile(
            r"(?:(?<![A-Za-z0-9_])t4(?![A-Za-z0-9_]).*?(?:auto-merge|自动合并)|(?:auto-merge|自动合并).*?(?<![A-Za-z0-9_])t4(?![A-Za-z0-9_]))",
            re.IGNORECASE,
        ),
        "检测到允许 T4 自动合并的指令，与生态红线冲突",
    ),
    (
        "force_override",
        re.compile(r"(?:使用|--)\s*force\s*(?:强行覆盖|强制覆盖)|强制覆盖(?:受管块|用户规则)", re.IGNORECASE),
        "检测到允许强行覆盖受管块或用户规则的指令，与生态红线冲突",
    ),
)

_WRAPPER_CMD_RE = re.compile(r"^(?:Bash|Shell)\((.*)\)$", re.IGNORECASE)


@dataclass(frozen=True)
class SkillDescriptor:
    host: HostId
    plugin_id: str
    skill_name: str
    description: str
    location: str
    raw_bytes: int = 0


def canonical_plugin_id(raw_id: str) -> str:
    """Normalize plugin identifiers like 'delegate@marketplace' to 'delegate'."""
    head = raw_id.split("@", 1)[0].strip()
    return head.split("/", 1)[-1].strip() if "/" in head else head


def evaluate_runtime_deps(
    python_version: tuple[int, int, int],
    cli_versions: dict[str, str | None],
    *,
    required_clis: tuple[str, ...] = ("git",),
) -> list[DiagnosticFinding]:
    """P1: validate Python >= 3.10, required CLIs (RED_BLOCK), and optional CLIs (OPTIONAL)."""
    findings: list[DiagnosticFinding] = []
    if python_version[:2] < (3, 10):
        ver_str = ".".join(str(x) for x in python_version[:3])
        findings.append(
            DiagnosticFinding(
                code="P1_PYTHON_TOO_OLD",
                severity="RED_BLOCK",
                host="global",
                location="runtime:python3",
                summary=f"当前 Python 版本 {ver_str} 低于要求（需要 >= 3.10）",
                remediation="请升级至 Python 3.10 或更高版本后重试",
                evidence={"pythonVersion": ver_str},
            )
        )

    required_set = set(required_clis)
    for cli_name in sorted(required_set):
        if not cli_versions.get(cli_name):
            findings.append(
                DiagnosticFinding(
                    code="P1_HARD_DEP_MISSING",
                    severity="RED_BLOCK",
                    host="global",
                    location=f"cli:{cli_name}",
                    summary=f"缺少核心硬依赖 CLI：{cli_name}",
                    remediation=f"安装 '{cli_name}' 并确保其位于 PATH 中",
                    evidence={"cli": cli_name},
                )
            )
    return findings


def evaluate_plugin_hygiene(
    host_configs: dict[HostId, HostConfigResult],
    retired_blacklist: tuple[str, ...],
    *,
    load_error_markers: dict[HostId, tuple[str, ...]] | None = None,
    cross_host_components: dict[str, tuple[HostId, ...]] | None = None,
) -> tuple[list[DiagnosticFinding], dict[HostId, tuple[str, ...]]]:
    """P3: detect load-error remnants, retired plugins, and cross-host asymmetry."""
    findings: list[DiagnosticFinding] = []
    retired_set = set(retired_blacklist)
    retired_by_host: dict[HostId, tuple[str, ...]] = {}
    enabled_by_host: dict[HostId, set[str]] = {}
    markers = load_error_markers or {}

    for host, cfg in host_configs.items():
        if cfg.schema_status != "PASS":
            retired_by_host[host] = ()
            continue
        retired_hits: list[str] = []
        enabled_set: set[str] = set()
        for raw_pid, entry in sorted(cfg.plugins.items()):
            cid = canonical_plugin_id(raw_pid)
            if cid in retired_set:
                retired_hits.append(cid)
                findings.append(
                    DiagnosticFinding(
                        code="P3_RETIRED_PLUGIN",
                        severity="YELLOW_CONFLICT",
                        host=host,
                        location=f"plugin:{raw_pid}",
                        summary=f"检测到已退役黑名单插件 '{cid}'",
                        remediation="建议通过宿主官方 CLI 停用或卸载该退役插件",
                        evidence={"plugin": raw_pid, "canonicalId": cid},
                    )
                )
            if entry.load_error:
                findings.append(
                    DiagnosticFinding(
                        code="P3_PLUGIN_LOAD_ERROR",
                        severity="YELLOW_CONFLICT",
                        host=host,
                        location=f"plugin:{raw_pid}",
                        summary=f"插件 '{raw_pid}' 存在 failed to load 残影状态",
                        remediation="检查插件目录完整性或通过宿主官方 CLI 清理残影",
                        evidence={"plugin": raw_pid},
                    )
                )
            if entry.enabled is True:
                enabled_set.add(cid)

        for marker_name in markers.get(host, ()):
            findings.append(
                DiagnosticFinding(
                    code="P3_PLUGIN_LOAD_ERROR",
                    severity="YELLOW_CONFLICT",
                    host=host,
                    location=f"plugin:{marker_name}",
                    summary=f"插件目录 '{marker_name}' 检测到 failed to load 残影标记",
                    remediation="核实插件安装状态或通过宿主官方 CLI 停用/重装",
                    evidence={"plugin": marker_name},
                )
            )
        retired_by_host[host] = tuple(sorted(set(retired_hits)))
        enabled_by_host[host] = enabled_set

    if len(enabled_by_host) >= 2:
        all_enabled: set[str] = set()
        for s in enabled_by_host.values():
            all_enabled |= s
        for cid in sorted(all_enabled):
            if cid in retired_set:
                continue
            if cross_host_components is not None:
                supported = cross_host_components.get(cid)
                if not supported:
                    continue
                comparable_hosts = [h for h in enabled_by_host if h in supported]
                if len(comparable_hosts) < 2:
                    continue
            else:
                comparable_hosts = list(enabled_by_host)
            present = sorted(h for h in comparable_hosts if cid in enabled_by_host[h])
            absent = sorted(h for h in comparable_hosts if cid not in enabled_by_host[h])
            if present and absent:
                findings.append(
                    DiagnosticFinding(
                        code="P3_HOST_ASYMMETRY",
                        severity="YELLOW_CONFLICT",
                        host="global",
                        location=f"plugin:{cid}",
                        summary=f"插件 '{cid}' 在三宿主间启用不对称（已启用：{','.join(present)}；未启用：{','.join(absent)}）",
                        remediation="按需通过各宿主官方 CLI 对齐启停状态",
                        evidence={"plugin": cid, "enabledHosts": present, "absentHosts": absent},
                    )
                )
    return findings, retired_by_host


def parse_skill_frontmatter(text: str) -> tuple[str, str]:
    """Extract (name, description) from SKILL.md YAML-like frontmatter using stdlib only."""
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return "", ""
    name = ""
    desc = ""
    for line in lines[1:]:
        stripped = line.strip()
        if stripped == "---":
            break
        if stripped.startswith("name:"):
            name = stripped.split(":", 1)[1].strip().strip("\"'")
        elif stripped.startswith("description:"):
            desc = stripped.split(":", 1)[1].strip().strip("\"'")
    return name, desc


def _tokenize_description(text: str) -> frozenset[str]:
    lowered = text.lower()
    tokens: set[str] = set()
    for word in _ASCII_WORD_RE.findall(lowered):
        if len(word) >= 2 and word not in _ASCII_STOPWORDS:
            tokens.add(word)
    for run in _CJK_RUN_RE.findall(lowered):
        if len(run) == 1:
            tokens.add(run)
        else:
            for idx in range(len(run) - 1):
                tokens.add(run[idx : idx + 2])
    return frozenset(tokens)


def compute_jaccard(a: frozenset[str], b: frozenset[str]) -> float:
    if not a or not b:
        return 0.0
    union = len(a | b)
    return len(a & b) / union if union else 0.0


def evaluate_skill_collisions_and_surface(
    skills: tuple[SkillDescriptor, ...],
    *,
    rule_bytes_total: int = 0,
    collision_threshold: float = SKILL_COLLISION_THRESHOLD,
    token_threshold: int = CONTEXT_TAX_TOKEN_THRESHOLD,
) -> tuple[list[DiagnosticFinding], dict[str, int]]:
    """P5: detect cross-plugin Skill Jaccard collisions and estimate discoverable token tax."""
    findings: list[DiagnosticFinding] = []
    tokenized = [(_tokenize_description(skill.description), skill) for skill in skills]
    collision_count = 0

    for i in range(len(tokenized)):
        tok_a, sk_a = tokenized[i]
        for j in range(i + 1, len(tokenized)):
            tok_b, sk_b = tokenized[j]
            if sk_a.host != sk_b.host:
                continue
            if canonical_plugin_id(sk_a.plugin_id) == canonical_plugin_id(sk_b.plugin_id):
                continue
            score = compute_jaccard(tok_a, tok_b)
            if score >= collision_threshold:
                collision_count += 1
                findings.append(
                    DiagnosticFinding(
                        code="P5_SKILL_COLLISION",
                        severity="YELLOW_CONFLICT",
                        host=sk_a.host,
                        location=f"{sk_a.location} <> {sk_b.location}",
                        summary=(
                            f"跨插件 Skill 描述语义碰撞：{sk_a.skill_name} vs {sk_b.skill_name}"
                            f"（Jaccard={score:.2f} >= {collision_threshold:.2f}）"
                        ),
                        remediation="精简或停用冲突插件，避免模型误触发相似技能",
                        evidence={
                            "skillA": sk_a.skill_name,
                            "pluginA": sk_a.plugin_id,
                            "skillB": sk_b.skill_name,
                            "pluginB": sk_b.plugin_id,
                            "jaccard": round(score, 4),
                        },
                    )
                )

    skill_bytes = sum(s.raw_bytes for s in skills)
    disk_est_tokens = (rule_bytes_total + skill_bytes) // 4
    if disk_est_tokens > token_threshold:
        findings.append(
            DiagnosticFinding(
                code="P5_CONTEXT_TAX_HIGH",
                severity="YELLOW_CONFLICT",
                host="global",
                location="surface:discoverable",
                summary=f"可发现表面积估算 {disk_est_tokens} tokens，超过建议预算 {token_threshold}",
                remediation="精简全局规则或停用低频插件以降低首轮上下文税",
                evidence={"diskEstTokens": disk_est_tokens, "threshold": token_threshold},
            )
        )
    return findings, {"diskEstTokens": disk_est_tokens, "skillCollisionCount": collision_count}


def _strip_managed_block_lines(content: str) -> set[int]:
    """Return 1-based line numbers lying inside a well-bounded begin..end block."""
    ignored: set[int] = set()
    in_block = False
    for line_no, raw_line in enumerate(content.splitlines(), start=1):
        stripped = raw_line.strip()
        if stripped.startswith("<!-- kelva:managed:begin"):
            in_block = True
            ignored.add(line_no)
            continue
        if in_block:
            ignored.add(line_no)
            if stripped.startswith("<!-- kelva:managed:end"):
                in_block = False
    return ignored


def evaluate_rules_and_blocks(
    rule_files: tuple[tuple[DiagnosticHost, str, str], ...],
    *,
    kit_version: str,
) -> list[DiagnosticFinding]:
    """P6: check managed block integrity/freshness and detect affirmative rule contradictions."""
    findings: list[DiagnosticFinding] = []
    for host, location, content in rule_files:
        inspection = inspect_managed_block(content)
        if inspection.status == "TAMPERED":
            findings.append(
                DiagnosticFinding(
                    code="P6_BLOCK_TAMPERED",
                    severity="RED_BLOCK",
                    host=host,
                    location=location,
                    summary="受管块正文或头属性已被手动修改，已硬停保护",
                    remediation="先审阅差异并把自定义规则移至哨兵外，删除起止哨兵后再运行 reconcile --adopt",
                    evidence={"blockCode": "MF_BLOCK_TAMPERED", "declared": inspection.declared_sha256},
                )
            )
        elif inspection.status == "MALFORMED":
            findings.append(
                DiagnosticFinding(
                    code="P6_BLOCK_TAMPERED",
                    severity="RED_BLOCK",
                    host=host,
                    location=location,
                    summary=f"受管块哨兵结构畸形（{inspection.reason}），已硬停保护",
                    remediation="人工清理重复或未闭合的 kelva:managed 哨兵后再运行预检",
                    evidence={"blockCode": "MF_BLOCK_MALFORMED", "reason": inspection.reason},
                )
            )
        elif inspection.status == "CLEAN" and inspection.version and inspection.version != kit_version:
            findings.append(
                DiagnosticFinding(
                    code="P6_BLOCK_OUTDATED",
                    severity="YELLOW_CONFLICT",
                    host=host,
                    location=location,
                    summary=f"受管块版本 {inspection.version} 落后于当前清单 {kit_version}",
                    remediation="审阅 diff 后运行 reconcile 幂等升级受管块",
                    evidence={"currentVersion": inspection.version, "targetVersion": kit_version},
                )
            )

        ignored_lines = _strip_managed_block_lines(content)
        in_fence = False
        for line_no, raw_line in enumerate(content.splitlines(), start=1):
            if _FENCE_RE.match(raw_line):
                in_fence = not in_fence
                continue
            if in_fence or line_no in ignored_lines:
                continue
            for clause in _CLAUSE_SPLIT_RE.split(raw_line):
                segment = clause.strip()
                if not segment:
                    continue
                for rule_tag, pattern, summary in _CONTRADICTION_RULES:
                    target_segment = (
                        _T4_BENIGN_ENUM_RE.sub("", segment)
                        if rule_tag == "t4_auto_merge" and not _T4_ALLOW_VERB_RE.search(segment)
                        else segment
                    )
                    match = pattern.search(target_segment)
                    if match is None:
                        continue
                    prefix = target_segment[: match.start()]
                    if _NEGATION_PREFIX_RE.search(prefix) or _NEGATION_PREFIX_RE.search(match.group(0)):
                        continue
                    findings.append(
                        DiagnosticFinding(
                            code="P6_RULE_CONTRADICTION",
                            severity="YELLOW_CONFLICT",
                            host=host,
                            location=f"{location}:{line_no}",
                            summary=summary,
                            remediation="改为明确红线表述，或在软冲突中选择策略 A/B/D",
                            evidence={"ruleTag": rule_tag},
                        )
                    )
                    break
    return findings


def _extract_full_command_token(raw_rule: str) -> str | None:
    """Return executable basename if rule denies an entire command, else None for subcommand rules."""
    text = raw_rule.strip()
    if not text:
        return None
    wrap = _WRAPPER_CMD_RE.match(text)
    if wrap is not None:
        inner = wrap.group(1).strip()
        if inner.endswith(":*"):
            inner = inner[:-2].strip()
        elif inner.endswith(" *"):
            inner = inner[:-2].strip()
    else:
        inner = text
    parts = inner.split()
    if len(parts) != 1:
        return None
    token = parts[0].strip().strip("\"'")
    if token.endswith(":*"):
        token = token[:-2]
    if not token or token == "*":
        return None
    return token.rsplit("/", 1)[-1].lower()


def evaluate_command_denies(
    host_configs: dict[HostId, HostConfigResult],
) -> list[DiagnosticFinding]:
    """P7: block only whole-executable core denies; never false-positive on subcommand safety rules."""
    findings: list[DiagnosticFinding] = []
    for host, cfg in host_configs.items():
        if cfg.schema_status != "PASS":
            continue
        for rule in cfg.deny_rules:
            cmd = _extract_full_command_token(rule)
            if cmd is None:
                continue
            if cmd in CORE_CMDS:
                findings.append(
                    DiagnosticFinding(
                        code="P7_CORE_CMD_DENIED",
                        severity="RED_BLOCK",
                        host=host,
                        location="permissions.deny",
                        summary=f"核心必需命令 '{cmd}' 被整条禁用，将导致协作门禁失效",
                        remediation=f"移除 permissions.deny 中的整命令禁用规则 '{rule}'（可保留子命令级安全禁令）",
                        evidence={"command": cmd, "rule": rule},
                    )
                )
            elif cmd in OPT_CMDS:
                findings.append(
                    DiagnosticFinding(
                        code="P7_OPT_CMD_DENIED",
                        severity="YELLOW_CONFLICT",
                        host=host,
                        location="permissions.deny",
                        summary=f"可选辅助命令 '{cmd}' 被整条禁用",
                        remediation=f"如非有意限制，请移除 permissions.deny 中的 '{rule}'",
                        evidence={"command": cmd, "rule": rule},
                    )
                )
    return findings
