"""Read-only three-host configuration, plugin metadata, skill, and rule file probe."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from kelva.adapters.fs_safe import (
    IsolatedRoots,
    safe_iter_children,
    safe_path_exists,
    safe_read_text,
)
from kelva.core.conflicts import SkillDescriptor, canonical_plugin_id, parse_skill_frontmatter
from kelva.core.contracts import (
    check_component_contract,
    extract_interface_version,
    extract_plugin_metadata,
    extract_plugin_version,
    extract_pyproject_version,
    package_version,
    parse_interface_version,
)
from kelva.core.host_schema import (
    DelegateConfigResult,
    HostConfigResult,
    parse_agy_config,
    parse_claude_config,
    parse_codex_config,
    parse_delegate_config,
)
from kelva.core.manage_models import HostEvidence
from kelva.core.models import DiagnosticHost, HostId, KitManifest

_PLUGIN_MANIFEST_REL: dict[HostId, str] = {
    "agy": ".antigravity-plugin/plugin.json",
    "claude": ".claude-plugin/plugin.json",
    "codex": ".codex-plugin/plugin.json",
}


@dataclass(frozen=True)
class ObservedComponentVersion:
    host: HostId
    plugin_id: str
    version: str | None
    location: str
    directory: Path


@dataclass(frozen=True)
class HostProbeSnapshot:
    host_configs: dict[HostId, HostConfigResult]
    delegate_config: DelegateConfigResult
    load_error_markers: dict[HostId, tuple[str, ...]]
    observed_versions: tuple[ObservedComponentVersion, ...]
    skills: tuple[SkillDescriptor, ...]
    rule_files: tuple[tuple[DiagnosticHost, str, str], ...]
    rule_bytes_total: int


def _host_dirs(roots: IsolatedRoots) -> dict[HostId, tuple[Path, str, str, str]]:
    """Map host -> (config_file, config_rel, plugins_dir_rel, rule_file_rel)."""
    codex_rel = ".codex"
    try:
        codex_rel = roots.codex_home.relative_to(roots.home).as_posix()
    except ValueError:
        codex_rel = "<CODEX_HOME>"
    return {
        "agy": (
            roots.home / ".gemini/config/config.json",
            ".gemini/config/config.json",
            ".gemini/config/plugins",
            ".gemini/GEMINI.md",
        ),
        "claude": (
            roots.home / ".claude/settings.json",
            ".claude/settings.json",
            ".claude/plugins",
            ".claude/CLAUDE.md",
        ),
        "codex": (
            roots.codex_home / "config.toml",
            f"{codex_rel}/config.toml",
            f"{codex_rel}/plugins",
            f"{codex_rel}/AGENTS.md",
        ),
    }


def probe_status_evidence(
    roots: IsolatedRoots, manifest: KitManifest, snapshot: HostProbeSnapshot,
) -> dict[tuple[HostId, str], HostEvidence]:
    """Read display-only metadata. Cache entries never participate in preflight or ownership decisions."""
    result: dict[tuple[HostId, str], HostEvidence] = {}
    for host, (_, _, rel, _) in _host_dirs(roots).items():
        root = roots.codex_home if host == "codex" and not roots.isolated else roots.home
        plugins = roots.codex_home / "plugins" if host == "codex" else root / rel
        for comp in manifest.components:
            inst = comp.install
            if host not in comp.hosts or (inst and inst.driver == "python_cli"):
                continue
            key = (host, comp.id)
            dirs = [o.directory for o in snapshot.observed_versions if (o.host, o.plugin_id) == key]
            if host in ("claude", "codex") and inst and inst.marketplace_name:
                name = inst.plugin_name or comp.id
                selector = f"{name}@{inst.marketplace_name}"
                if selector in snapshot.host_configs[host].plugins:
                    cache = plugins / "cache" / inst.marketplace_name / name
                    dirs.extend(p for p in safe_iter_children(root, cache) if p.is_dir())
            if len(dirs) > 1:
                result[key] = HostEvidence(metadata="ambiguous")
                continue
            if not dirs:
                continue
            directory = dirs[0]
            declared_name, raw = extract_plugin_metadata(safe_read_text(root, directory / _PLUGIN_MANIFEST_REL[host]))
            if declared_name is not None and declared_name != (inst.plugin_name if inst else comp.id):
                result[key] = HostEvidence()
                continue
            if raw is None:
                raw = extract_pyproject_version(safe_read_text(root, directory / "pyproject.toml"))
            package = package_version(raw)
            interface = extract_interface_version(safe_read_text(root, directory / "interface.json"))
            version = interface if comp.contract.type == "interface_json" else package
            ok = None
            if version:
                ok, _ = check_component_contract(comp, version, host=host, location=rel)
            result[key] = HostEvidence(
                metadata="found" if package else "unknown",
                package_version=package,
                interface_version=interface if parse_interface_version(interface) else None,
                contract_ok=ok,
            )
    return result


def _probe_plugin_dir(
    root: Path,
    host: HostId,
    plugin_dir: Path,
    plugins_rel: str,
) -> tuple[bool, ObservedComponentVersion | None, list[SkillDescriptor]]:
    name = plugin_dir.name
    cid = canonical_plugin_id(name)
    plugin_rel = f"{plugins_rel}/{name}"
    has_load_error = safe_path_exists(plugin_dir / ".load-error")

    # Check contract version sources in deterministic precedence.
    interface_path = plugin_dir / "interface.json"
    interface_text = safe_read_text(root, interface_path)
    obs_ver: str | None = extract_interface_version(interface_text)
    obs_loc = f"{plugin_rel}/interface.json"

    if obs_ver is None:
        manifest_rel = _PLUGIN_MANIFEST_REL[host]
        manifest_text = safe_read_text(root, plugin_dir / manifest_rel)
        obs_ver = extract_plugin_version(manifest_text)
        obs_loc = f"{plugin_rel}/{manifest_rel}"

    if obs_ver is None:
        pyproject_text = safe_read_text(root, plugin_dir / "pyproject.toml")
        obs_ver = extract_pyproject_version(pyproject_text)
        obs_loc = f"{plugin_rel}/pyproject.toml"

    observed = ObservedComponentVersion(host, cid, obs_ver, obs_loc, plugin_dir)

    skills: list[SkillDescriptor] = []
    skills_dir = plugin_dir / "skills"
    for skill_entry in safe_iter_children(root, skills_dir):
        if not skill_entry.is_dir():
            continue
        skill_md = skill_entry / "SKILL.md"
        text = safe_read_text(root, skill_md)
        if text is None:
            continue
        s_name, s_desc = parse_skill_frontmatter(text)
        skills.append(
            SkillDescriptor(
                host=host,
                plugin_id=cid,
                skill_name=s_name or skill_entry.name,
                description=s_desc,
                location=f"{plugin_rel}/skills/{skill_entry.name}/SKILL.md",
                raw_bytes=len(text.encode("utf-8")),
            )
        )
    return has_load_error, observed, skills


def probe_hosts(roots: IsolatedRoots, *, repo_path: Path | None = None) -> HostProbeSnapshot:
    """Perform a strictly read-only snapshot of three hosts and optional target repo rules."""
    host_configs: dict[HostId, HostConfigResult] = {}
    load_error_markers: dict[HostId, tuple[str, ...]] = {}
    observed_versions: list[ObservedComponentVersion] = []
    skills: list[SkillDescriptor] = []
    rule_files: list[tuple[DiagnosticHost, str, str]] = []
    rule_bytes_total = 0

    host_layout = _host_dirs(roots)
    for host, (cfg_path, cfg_rel, plugins_rel, rule_rel) in host_layout.items():
        cfg_root = roots.codex_home if host == "codex" and not roots.isolated else roots.home
        raw_cfg = safe_read_text(cfg_root, cfg_path)
        if host == "agy":
            host_configs[host] = parse_agy_config(raw_cfg, location=cfg_rel)
        elif host == "claude":
            host_configs[host] = parse_claude_config(raw_cfg, location=cfg_rel)
        else:
            host_configs[host] = parse_codex_config(raw_cfg, location=cfg_rel)

        rule_path = (roots.codex_home / "AGENTS.md") if host == "codex" else (roots.home / rule_rel)
        rule_text = safe_read_text(cfg_root, rule_path)
        if rule_text is not None:
            rule_files.append((host, rule_rel, rule_text))
            rule_bytes_total += len(rule_text.encode("utf-8"))

        plugins_dir = (roots.codex_home / "plugins") if host == "codex" else (roots.home / plugins_rel)
        markers: list[str] = []
        for entry in safe_iter_children(cfg_root, plugins_dir):
            if not entry.is_dir():
                continue
            is_err, obs, entry_skills = _probe_plugin_dir(cfg_root, host, entry, plugins_rel)
            if is_err:
                markers.append(entry.name)
            if obs is not None:
                observed_versions.append(obs)
            skills.extend(entry_skills)
        load_error_markers[host] = tuple(sorted(set(markers)))

    delegate_root = roots.xdg_config_home if not roots.isolated else roots.home
    delegate_path = roots.xdg_config_home / "delegate/config.json"
    delegate_rel = ".config/delegate/config.json"
    try:
        delegate_rel = delegate_path.relative_to(roots.home).as_posix()
    except ValueError:
        delegate_rel = "<XDG_CONFIG_HOME>/delegate/config.json"
    delegate_cfg = parse_delegate_config(safe_read_text(delegate_root, delegate_path), location=delegate_rel)

    if repo_path is not None:
        repo_root = repo_path.resolve(strict=False)
        for rel_name in ("AGENTS.md", "CLAUDE.md"):
            cand = repo_root / rel_name
            text = safe_read_text(repo_root, cand)
            if text is not None:
                rule_files.append(("repo", rel_name, text))
                rule_bytes_total += len(text.encode("utf-8"))

    return HostProbeSnapshot(
        host_configs=host_configs,
        delegate_config=delegate_cfg,
        load_error_markers=load_error_markers,
        observed_versions=tuple(observed_versions),
        skills=tuple(skills),
        rule_files=tuple(rule_files),
        rule_bytes_total=rule_bytes_total,
    )
