"""Read-only three-host configuration, plugin metadata, skill, and rule file probe."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from kelva.adapters.fs_safe import IsolatedRoots, safe_iter_children, safe_read_text, safe_resolve_under
from kelva.core.conflicts import SkillDescriptor, canonical_plugin_id, parse_skill_frontmatter
from kelva.core.contracts import (
    extract_interface_version,
    extract_plugin_version,
    extract_pyproject_version,
)
from kelva.core.host_schema import (
    DelegateConfigResult,
    HostConfigResult,
    parse_agy_config,
    parse_claude_config,
    parse_codex_config,
    parse_delegate_config,
)
from kelva.core.models import DiagnosticHost, HostId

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


def _probe_plugin_dir(
    root: Path,
    host: HostId,
    plugin_dir: Path,
    plugins_rel: str,
) -> tuple[bool, ObservedComponentVersion | None, list[SkillDescriptor]]:
    name = plugin_dir.name
    cid = canonical_plugin_id(name)
    plugin_rel = f"{plugins_rel}/{name}"
    has_load_error = (plugin_dir / ".load-error").exists()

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

    observed = ObservedComponentVersion(host=host, plugin_id=cid, version=obs_ver, location=obs_loc)

    skills: list[SkillDescriptor] = []
    skills_dir = plugin_dir / "skills"
    if skills_dir.exists() or skills_dir.is_symlink():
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
        if plugins_dir.exists() or plugins_dir.is_symlink():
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
            if not cand.exists() and not cand.is_symlink():
                continue
            safe_resolve_under(repo_root, cand, allow_missing=False)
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
