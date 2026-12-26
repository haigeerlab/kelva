"""Declarative kit manifest parsing, supply-chain checks, and dynamic block rendering."""

from __future__ import annotations

import json
import re
from typing import Any

from kelva.core.managed_block import build_managed_block
from kelva.core.manifest_install import parse_install_spec
from kelva.core.models import (
    CONTRACT_TYPES,
    EXIT_BLOCK_OR_PROTOCOL,
    HOST_IDS,
    ComponentContract,
    ComponentKind,
    ComponentSource,
    ComponentSpec,
    EffectiveHostState,
    HostId,
    KelvaError,
    KitManifest,
    ManagedBlock,
    ResolvedSelection,
)
from kelva.core.redact import assert_no_private_leak

_TOP_LEVEL_KEYS = frozenset({"schemaVersion", "kitVersion", "profiles", "retiredBlacklist", "components"})
_COMPONENT_KEYS = frozenset(
    {
        "id",
        "kind",
        "hosts",
        "dependsOn",
        "source",
        "contract",
        "capabilities",
        "fallbackSkills",
        "fallbackAgents",
        "optional",
        "summary",
        "recommendedFor",
        "install",
    }
)
_SOURCE_KEYS = frozenset({"repo", "tag", "commit"})
_CONTRACT_KEYS = frozenset({"type", "major", "minMinor", "minVersion", "maxExclusive"})
_SEMVER_RE = re.compile(r"^v?(\d+)\.(\d+)\.(\d+)(?:-[0-9A-Za-z.-]+)?$")
_COMMIT_SHA_RE = re.compile(r"^[0-9a-f]{40}$")
_ZERO_SHA = "0" * 40
_FORBIDDEN_REF_TOKENS = frozenset({"main", "master", "head", "latest"})
_URL_SCRIPT_RE = re.compile(r"(?:https?://|curl\s|wget\s|\|\s*(?:ba)?sh)", re.IGNORECASE)
_REPO_SLUG_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]*$")

_SELF_COMPONENT_IDS: tuple[str, ...] = (
    "autopilot-hub",
    "autopilot",
    "arch-harness",
    "spec-guard",
    "delegate",
    "kb",
    "agent-relay",
    "role-hub",
)

_ACTIVE_LINES: dict[str, str] = {
    "arch-harness": "- 工程护栏：`arch-harness`（分层/底线/分阶段门禁）",
    "agent-skills": "- 通用技能兜底：`agent-skills`（按需加载 `SKILL.md`）",
    "autopilot": "- 治理/发版：`autopilot`（T4 防自放权与门禁流程）",
    "delegate": "- 异厂商终检：`delegate`（只读审查默认跨厂商后端）",
    "spec-guard": "- 多模块 Spec：`spec-guard`（`spec/CAPABILITY-MAP.md` 与阶段提示）",
    "kb": "- 知识库：`kb`（仅按需检索/确认沉淀，禁读写隐私库）",
    "agent-relay": "- 跨宿主协作：`agent-relay`（非阻塞信箱按需协作）",
    "role-hub": "- 异步角色网关：`role-hub`（外部工单与异步协同）",
}

_FALLBACK_DOMAIN_LABELS: dict[str, str] = {
    "arch-harness": "仓内门禁",
    "autopilot": "治理与 PR",
    "delegate": "代码审查",
    "spec-guard": "规格拆解",
    "kb": "经验检索",
    "agent-relay": "跨宿主协作",
    "role-hub": "任务协同",
    "agent-skills": "通用技能",
}


def _schema_error(msg: str) -> KelvaError:
    return KelvaError("MF_SCHEMA_INVALID", msg, exit_code=EXIT_BLOCK_OR_PROTOCOL)


def _require_str(value: Any, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise _schema_error(f"Field '{label}' must be a non-empty string")
    return value.strip()


def _require_str_tuple(value: Any, label: str) -> tuple[str, ...]:
    if not isinstance(value, list) or not all(isinstance(item, str) and item.strip() for item in value):
        raise _schema_error(f"Field '{label}' must be a list of non-empty strings")
    return tuple(item.strip() for item in value)


def _parse_kind(raw: Any, cid: str) -> ComponentKind:
    if raw == "plugin":
        return "plugin"
    if raw == "cli":
        return "cli"
    if raw == "upstream":
        return "upstream"
    raise _schema_error(f"Component '{cid}' kind must be one of ['cli', 'plugin', 'upstream']")


def _parse_hosts(raw: Any, cid: str) -> tuple[HostId, ...]:
    hosts_raw = _require_str_tuple(raw, f"{cid}.hosts")
    if not hosts_raw:
        raise _schema_error(f"Component '{cid}' hosts must be non-empty subset of {list(HOST_IDS)}")
    validated: list[HostId] = []
    for item in hosts_raw:
        if item == "agy":
            validated.append("agy")
        elif item == "claude":
            validated.append("claude")
        elif item == "codex":
            validated.append("codex")
        else:
            raise _schema_error(f"Component '{cid}' hosts must be non-empty subset of {list(HOST_IDS)}")
    return tuple(validated)


def _require_int(value: Any, label: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise _schema_error(f"Field '{label}' must be a non-negative integer")
    return value


def _parse_source(raw: Any, comp_id: str) -> ComponentSource:
    if not isinstance(raw, dict):
        raise _schema_error(f"Component '{comp_id}' source must be an object")
    extra = set(raw.keys()) - _SOURCE_KEYS
    if extra:
        raise _schema_error(f"Component '{comp_id}' source has unknown fields: {sorted(extra)}")
    repo = raw.get("repo")
    if not isinstance(repo, str) or not repo.strip():
        raise _schema_error(f"Component '{comp_id}' source.repo must be a non-empty string")
    repo = repo.strip()
    if _URL_SCRIPT_RE.search(repo) or not _REPO_SLUG_RE.match(repo):
        raise KelvaError(
            "MF_UNPINNED_SOURCE",
            f"Component '{comp_id}' source.repo must be an owner/repo slug (no script URL)",
            exit_code=EXIT_BLOCK_OR_PROTOCOL,
        )
    commit = raw.get("commit")
    if not isinstance(commit, str) or not commit.strip():
        raise KelvaError(
            "MF_UNPINNED_SOURCE",
            f"Component '{comp_id}' source.commit is required (40-char lowercase hex SHA)",
            exit_code=EXIT_BLOCK_OR_PROTOCOL,
        )
    commit = commit.strip()
    if (
        commit.lower() in _FORBIDDEN_REF_TOKENS
        or _URL_SCRIPT_RE.search(commit)
        or not _COMMIT_SHA_RE.match(commit)
        or commit == _ZERO_SHA
    ):
        raise KelvaError(
            "MF_UNPINNED_SOURCE",
            f"Component '{comp_id}' source.commit must be a pinned 40-char lowercase hex SHA",
            exit_code=EXIT_BLOCK_OR_PROTOCOL,
        )
    tag_raw = raw.get("tag")
    tag: str | None = None
    if tag_raw is not None:
        if not isinstance(tag_raw, str) or not tag_raw.strip():
            raise _schema_error(f"Component '{comp_id}' source.tag must be a non-empty string")
        tag = tag_raw.strip()
        if tag.lower() in _FORBIDDEN_REF_TOKENS or _URL_SCRIPT_RE.search(tag) or not _SEMVER_RE.match(tag):
            raise KelvaError(
                "MF_UNPINNED_SOURCE",
                f"Component '{comp_id}' source.tag must be a valid SemVer tag label",
                exit_code=EXIT_BLOCK_OR_PROTOCOL,
            )
    return ComponentSource(repo=repo, commit=commit, tag=tag)


def _parse_contract(raw: Any, comp_id: str) -> ComponentContract:
    if not isinstance(raw, dict):
        raise _schema_error(f"Component '{comp_id}' contract must be an object")
    extra = set(raw.keys()) - _CONTRACT_KEYS
    if extra:
        raise _schema_error(f"Component '{comp_id}' contract has unknown fields: {sorted(extra)}")
    ctype = raw.get("type")
    if not isinstance(ctype, str) or ctype not in CONTRACT_TYPES:
        raise _schema_error(f"Component '{comp_id}' contract.type must be one of {sorted(CONTRACT_TYPES)}")
    if ctype == "interface_json":
        return ComponentContract(
            type="interface_json",
            major=_require_int(raw.get("major"), f"{comp_id}.contract.major"),
            min_minor=_require_int(raw.get("minMinor"), f"{comp_id}.contract.minMinor"),
        )
    min_ver = _require_str(raw.get("minVersion"), f"{comp_id}.contract.minVersion")
    max_exc = _require_str(raw.get("maxExclusive"), f"{comp_id}.contract.maxExclusive")
    if not _SEMVER_RE.match(min_ver) or not _SEMVER_RE.match(max_exc):
        raise _schema_error(f"Component '{comp_id}' contract versions must be SemVer strings")
    return ComponentContract(type="semver_range", min_version=min_ver, max_exclusive=max_exc)


def _validate_dependencies(comp_map: dict[str, ComponentSpec], profiles: dict[str, tuple[str, ...]]) -> None:
    for comp in comp_map.values():
        for dep in comp.depends_on:
            if dep not in comp_map:
                raise KelvaError(
                    "MF_DEPENDENCY_CYCLE",
                    f"Component '{comp.id}' depends on unknown component '{dep}'",
                    exit_code=EXIT_BLOCK_OR_PROTOCOL,
                )
    for prof_name, ids in profiles.items():
        for cid in ids:
            if cid not in comp_map:
                raise _schema_error(f"Profile '{prof_name}' references unknown component '{cid}'")

    # 3-color DFS cycle detection (0=unvisited, 1=visiting, 2=visited).
    state: dict[str, int] = {}

    def _visit(cid: str) -> None:
        state[cid] = 1
        for dep in comp_map[cid].depends_on:
            dep_state = state.get(dep, 0)
            if dep_state == 1:
                raise KelvaError(
                    "MF_DEPENDENCY_CYCLE",
                    f"Dependency cycle detected involving '{cid}' -> '{dep}'",
                    exit_code=EXIT_BLOCK_OR_PROTOCOL,
                )
            if dep_state == 0:
                _visit(dep)
        state[cid] = 2

    for cid in comp_map:
        if state.get(cid, 0) == 0:
            _visit(cid)


def parse_manifest(raw: dict[str, Any]) -> KitManifest:
    """Validate raw kelva.json dict and return an immutable KitManifest."""
    if not isinstance(raw, dict):
        raise _schema_error("Manifest root must be a JSON object")
    assert_no_private_leak(json.dumps(raw, ensure_ascii=False), context="manifest")

    extra = set(raw.keys()) - _TOP_LEVEL_KEYS
    if extra:
        raise _schema_error(f"Unknown top-level manifest fields: {sorted(extra)}")
    missing = _TOP_LEVEL_KEYS - set(raw.keys())
    if missing:
        raise _schema_error(f"Missing required top-level manifest fields: {sorted(missing)}")

    schema_version = raw.get("schemaVersion")
    if isinstance(schema_version, bool) or schema_version != 1:
        raise _schema_error("Field 'schemaVersion' must be integer 1")
    kit_version = _require_str(raw.get("kitVersion"), "kitVersion")
    if not _SEMVER_RE.match(kit_version):
        raise _schema_error("Field 'kitVersion' must be a SemVer string")

    raw_profiles = raw.get("profiles")
    if not isinstance(raw_profiles, dict) or not raw_profiles:
        raise _schema_error("Field 'profiles' must be a non-empty object")
    profiles: dict[str, tuple[str, ...]] = {}
    for prof_name, prof_list in raw_profiles.items():
        if not isinstance(prof_name, str) or not prof_name.strip():
            raise _schema_error("Profile name must be a non-empty string")
        profiles[prof_name] = _require_str_tuple(prof_list, f"profiles.{prof_name}")

    retired_blacklist = _require_str_tuple(raw.get("retiredBlacklist"), "retiredBlacklist")

    raw_components = raw.get("components")
    if not isinstance(raw_components, list) or not raw_components:
        raise _schema_error("Field 'components' must be a non-empty list")

    components: list[ComponentSpec] = []
    seen_ids: set[str] = set()
    for idx, item in enumerate(raw_components):
        if not isinstance(item, dict):
            raise _schema_error(f"components[{idx}] must be an object")
        c_extra = set(item.keys()) - _COMPONENT_KEYS
        if c_extra:
            raise _schema_error(f"components[{idx}] has unknown fields: {sorted(c_extra)}")
        cid = _require_str(item.get("id"), f"components[{idx}].id")
        if not _ID_RE.match(cid):
            raise _schema_error(f"Component id '{cid}' must be kebab-case")
        if cid in seen_ids:
            raise _schema_error(f"Duplicate component id '{cid}'")
        seen_ids.add(cid)
        kind = _parse_kind(item.get("kind"), cid)
        hosts = _parse_hosts(item.get("hosts"), cid)
        optional = item.get("optional", False)
        if not isinstance(optional, bool):
            raise _schema_error(f"Component '{cid}' optional must be a boolean")
        raw_summary = item.get("summary")
        summary = ""
        if raw_summary is not None:
            if not isinstance(raw_summary, str):
                raise _schema_error(f"Component '{cid}' summary must be a string")
            summary = raw_summary.strip()
        raw_rec = item.get("recommendedFor")
        recommended_for = ""
        if raw_rec is not None:
            if not isinstance(raw_rec, str):
                raise _schema_error(f"Component '{cid}' recommendedFor must be a string")
            recommended_for = raw_rec.strip()
        install_spec = parse_install_spec(item.get("install"), cid)
        components.append(
            ComponentSpec(
                id=cid,
                kind=kind,
                hosts=hosts,
                depends_on=_require_str_tuple(item.get("dependsOn", []), f"{cid}.dependsOn"),
                source=_parse_source(item.get("source"), cid),
                contract=_parse_contract(item.get("contract"), cid),
                capabilities=_require_str_tuple(item.get("capabilities", []), f"{cid}.capabilities"),
                fallback_skills=_require_str_tuple(item.get("fallbackSkills", []), f"{cid}.fallbackSkills"),
                fallback_agents=_require_str_tuple(item.get("fallbackAgents", []), f"{cid}.fallbackAgents"),
                optional=optional,
                summary=summary,
                recommended_for=recommended_for,
                install=install_spec,
            )
        )

    comp_map = {comp.id: comp for comp in components}
    _validate_dependencies(comp_map, profiles)
    return KitManifest(
        schema_version=1,
        kit_version=kit_version,
        profiles=profiles,
        retired_blacklist=retired_blacklist,
        components=tuple(components),
    )


def resolve_selection(
    manifest: KitManifest,
    *,
    profile: str | None = None,
    plugins: tuple[str, ...] = (),
) -> ResolvedSelection:
    """Resolve a profile or plugin subset with transitive dependency expansion."""
    comp_map = manifest.component_map()
    requested: list[str] = []
    if profile is not None:
        if profile not in manifest.profiles:
            raise _schema_error(f"Unknown profile '{profile}'")
        requested.extend(manifest.profiles[profile])
    for pid in plugins:
        if pid not in comp_map:
            raise _schema_error(f"Unknown component id '{pid}'")
        if pid not in requested:
            requested.append(pid)
    if not requested:
        raise _schema_error("At least one profile or plugin must be specified")

    ordered: list[str] = []
    visited: set[str] = set()

    def _expand(cid: str) -> None:
        if cid in visited:
            return
        visited.add(cid)
        for dep in comp_map[cid].depends_on:
            _expand(dep)
        ordered.append(cid)

    for cid in requested:
        _expand(cid)

    return ResolvedSelection(
        profile=profile,
        requested_ids=tuple(requested),
        ordered_ids=tuple(ordered),
        components=tuple(comp_map[cid] for cid in ordered),
    )


def _assert_zero_absent_mentions(body_text: str, active_set: set[str]) -> None:
    """Ensure inactive or degraded self-hosted component IDs never appear in rendered text."""
    for comp_id in _SELF_COMPONENT_IDS:
        if comp_id in active_set:
            continue
        pattern = re.compile(rf"(?<![A-Za-z0-9_-]){re.escape(comp_id)}(?![A-Za-z0-9_-])")
        if pattern.search(body_text):
            raise KelvaError(
                "MF_SCHEMA_INVALID",
                f"Inactive component '{comp_id}' leaked into managed block",
                exit_code=EXIT_BLOCK_OR_PROTOCOL,
            )


def render_managed_block(
    manifest: KitManifest,
    effective_state: EffectiveHostState,
    host: HostId,
    profile_label: str,
) -> ManagedBlock:
    """Deterministically render an inline managed block for one host (<= 30 lines)."""
    if host not in HOST_IDS:
        raise _schema_error(f"Unsupported host '{host}'")
    comp_map = manifest.component_map()
    degraded_set = set(effective_state.degraded_ids)
    active_ids = [cid for cid in effective_state.active_ids if cid in comp_map and cid not in degraded_set]
    active_set = set(active_ids)
    # Include alias autopilot-hub as allowed only when autopilot is active.
    allowed_mentions = set(active_set)
    if "autopilot" in active_set:
        allowed_mentions.add("autopilot-hub")
    fallback_set = set(effective_state.available_fallbacks)

    lines: list[str] = [
        f"## Kelva 协作仲裁（host={host}）",
        "- 原则：单装可用、多装按需协同；禁凭记忆猜 API，安全敏感域默认加护，严禁伪造 `PASS`。",
        "- 硬门禁：Bug 先复现再最小修复；涉及认证/输入/密钥走安全审查；新多模块先出能力图。",
    ]

    for comp in manifest.components:
        if comp.id in active_set:
            lines.append(_ACTIVE_LINES.get(comp.id, f"- 组件：`{comp.id}`"))

    # Group fallback entries for inactive/degraded components without naming them.
    fallback_items: list[str] = []
    unavailable_domains: list[str] = []
    for comp in manifest.components:
        if comp.id in active_set:
            continue
        domain = _FALLBACK_DOMAIN_LABELS.get(comp.id, "扩展域")
        candidates = list(comp.fallback_skills) + list(comp.fallback_agents)
        matched = [name for name in candidates if name in fallback_set]
        if matched:
            fallback_items.append(f"{domain}→`{matched[0]}`")
        else:
            unavailable_domains.append(domain)

    if fallback_items:
        lines.append(f"- 回落：{'；'.join(fallback_items)}。")
    if unavailable_domains:
        lines.append(f"- 兜底缺省：{'/'.join(unavailable_domains)}（按标准流程手工核验，禁跳过检查）。")

    lines.append("- 收口：改码前核对边界，提交前去油复核 Diff；涉 UI 变更附真实前后对比与零报错证据。")

    _assert_zero_absent_mentions("\n".join(lines), allowed_mentions)
    return build_managed_block(lines, version=manifest.kit_version, profile_label=profile_label)
