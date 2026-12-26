"""Pure state machine, DAG closure, diffing, and text rendering for `kelva setup` (zero I/O)."""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Literal, Mapping

from kelva.core.host_schema import HostConfigResult
from kelva.core.manage_models import SetupDiff, StatusReport
from kelva.core.manager import _check_preflight_gate, _plugin_state_on_host, plan_plugin_install, plan_plugin_remove
from kelva.core.manifest import resolve_selection
from kelva.core.models import EXIT_OK, HOST_IDS, DoctorReport, HostId, KitManifest

SetupMode = Literal["select", "hosts", "confirm"]

_PRESET_KEYS: dict[str, str] = {"l": "lite", "s": "standard", "f": "full"}


@dataclass(frozen=True)
class SetupSessionState:
    mode: SetupMode
    cursor: int
    host_cursor: int
    all_ids: tuple[str, ...]
    initial_checked: frozenset[str]
    checked: frozenset[str]
    preset_applied: bool
    available_hosts: dict[HostId, bool]
    target_hosts: tuple[HostId, ...]
    initial_hosts: tuple[HostId, ...] = ()
    touched_ids: frozenset[str] = frozenset()
    skipped_hosts: tuple[str, ...] = ()
    notice: str = ""
    confirmed: bool = False
    cancelled: bool = False


def _transitive_deps(manifest: KitManifest, cid: str) -> set[str]:
    comp_map = manifest.component_map()
    deps: set[str] = set()
    stack = list(comp_map[cid].depends_on) if cid in comp_map else []
    while stack:
        dep = stack.pop()
        if dep in deps or dep not in comp_map:
            continue
        deps.add(dep)
        stack.extend(comp_map[dep].depends_on)
    return deps


def _transitive_dependents(manifest: KitManifest, cid: str) -> set[str]:
    rev: dict[str, list[str]] = {}
    for comp in manifest.components:
        for dep in comp.depends_on:
            rev.setdefault(dep, []).append(comp.id)
    found: set[str] = set()
    stack = list(rev.get(cid, ()))
    while stack:
        dependent = stack.pop()
        if dependent in found:
            continue
        found.add(dependent)
        stack.extend(rev.get(dependent, ()))
    return found


def init_setup_state(
    manifest: KitManifest,
    host_configs: Mapping[HostId, HostConfigResult],
    available_hosts: Mapping[HostId, bool],
    cli_versions: Mapping[str, str | None],
    target_hosts: tuple[HostId, ...],
    skipped_hosts: tuple[str, ...] = (),
) -> SetupSessionState:
    """Initialize interactive setup state reflecting currently enabled components."""
    all_ids = tuple(comp.id for comp in manifest.components)
    enabled: set[str] = set()
    for comp in manifest.components:
        inst = comp.install
        if inst is not None and inst.driver == "python_cli":
            entry_bin = inst.entry_bin or comp.id
            if cli_versions.get(entry_bin):
                enabled.add(comp.id)
            continue
        for host in target_hosts:
            if host not in comp.hosts:
                continue
            cfg = host_configs.get(host)
            if cfg is not None and _plugin_state_on_host(cfg, comp.id, degraded=False) == "enabled":
                enabled.add(comp.id)
                break
    initial = frozenset(enabled)
    return SetupSessionState(
        mode="select",
        cursor=0,
        host_cursor=0,
        all_ids=all_ids,
        initial_checked=initial,
        checked=initial,
        preset_applied=False,
        available_hosts={h: bool(available_hosts.get(h, False)) for h in HOST_IDS},
        target_hosts=target_hosts,
        initial_hosts=target_hosts,
        touched_ids=frozenset(),
        skipped_hosts=skipped_hosts,
    )


def _toggle_component(manifest: KitManifest, state: SetupSessionState, cid: str) -> SetupSessionState:
    next_checked = set(state.checked)
    next_touched = set(state.touched_ids)
    next_touched.add(cid)
    notice = ""
    if cid in next_checked:
        dependents = sorted(d for d in _transitive_dependents(manifest, cid) if d in next_checked)
        next_checked.discard(cid)
        for dep in dependents:
            next_checked.discard(dep)
            next_touched.add(dep)
        if dependents:
            notice = f"取消 {cid} 已同步取消依赖项：{', '.join(dependents)}"
    else:
        deps = sorted(d for d in _transitive_deps(manifest, cid) if d not in next_checked)
        next_checked.add(cid)
        for dep in deps:
            next_checked.add(dep)
            next_touched.add(dep)
        if deps:
            notice = f"勾选 {cid} 已自动补齐依赖：{', '.join(deps)}"
    return replace(state, checked=frozenset(next_checked), touched_ids=frozenset(next_touched), notice=notice)


def _apply_preset(manifest: KitManifest, state: SetupSessionState, preset_name: str) -> SetupSessionState:
    if preset_name not in manifest.profiles:
        return state
    selection = resolve_selection(manifest, profile=preset_name)
    return replace(
        state,
        checked=frozenset(selection.ordered_ids),
        preset_applied=True,
        notice=f"已应用预设 {preset_name}（含依赖闭包共 {len(selection.ordered_ids)} 项）",
    )


def _toggle_host(state: SetupSessionState, host: HostId) -> SetupSessionState:
    if not state.available_hosts.get(host, False):
        return replace(state, notice=f"宿主 {host} 未检测到官方 CLI，无法启用")
    current = list(state.target_hosts)
    if host in current:
        if len(current) == 1:
            return replace(state, notice="至少保留 1 个可用目标宿主")
        current.remove(host)
        return replace(state, target_hosts=tuple(current), notice=f"已取消目标宿主：{host}")
    ordered = tuple(h for h in HOST_IDS if h == host or h in current)
    return replace(state, target_hosts=ordered, notice=f"已加入目标宿主：{host}")


def apply_setup_key(manifest: KitManifest, state: SetupSessionState, key: str) -> SetupSessionState:
    """Apply a single normalized keypress to SetupSessionState."""
    k = key.lower()
    if k == "ctrl_c":
        return replace(state, cancelled=True, notice="已取消（零写入）")

    if state.mode == "confirm":
        if k == "y":
            return replace(state, confirmed=True, notice="")
        if k == "b":
            return replace(state, mode="select", notice="")
        if k in ("n", "q", "esc", "enter"):
            return replace(state, cancelled=True, notice="已按默认 N 取消（零写入）")
        return state

    if state.mode == "hosts":
        if k in ("up", "k"):
            return replace(state, host_cursor=(state.host_cursor - 1) % len(HOST_IDS), notice="")
        if k in ("down", "j"):
            return replace(state, host_cursor=(state.host_cursor + 1) % len(HOST_IDS), notice="")
        if k == "space":
            return _toggle_host(state, HOST_IDS[state.host_cursor])
        if k in ("enter", "b", "h", "esc"):
            return replace(state, mode="select", notice="")
        if k == "q":
            return replace(state, cancelled=True, notice="已取消（零写入）")
        return state

    # mode == "select"
    if k in ("up", "k"):
        return replace(state, cursor=(state.cursor - 1) % len(state.all_ids), notice="")
    if k in ("down", "j"):
        return replace(state, cursor=(state.cursor + 1) % len(state.all_ids), notice="")
    if k == "space":
        return _toggle_component(manifest, state, state.all_ids[state.cursor])
    if k in _PRESET_KEYS:
        return _apply_preset(manifest, state, _PRESET_KEYS[k])
    if k == "h":
        return replace(state, mode="hosts", notice="使用 ↑/↓ 与 Space 切换目标宿主，Enter 返回")
    if k == "enter":
        return replace(state, mode="confirm", notice="")
    if k in ("q", "esc"):
        return replace(state, cancelled=True, notice="已取消（零写入）")
    return state


def apply_numbered_input(manifest: KitManifest, state: SetupSessionState, line: str) -> SetupSessionState:
    """Apply one line of plain-text numbered menu input (non-TTY / CI fallback)."""
    raw = line.strip().lower()
    if state.mode == "confirm":
        if raw == "y":
            return replace(state, confirmed=True, notice="")
        if raw == "b":
            return replace(state, mode="select", notice="")
        return replace(state, cancelled=True, notice="已按默认 N 取消（零写入）")

    if raw in ("q", "quit", "exit"):
        return replace(state, cancelled=True, notice="已取消（零写入）")
    if raw in ("", "done", "ok"):
        return replace(state, mode="confirm", notice="")
    if raw in _PRESET_KEYS:
        return _apply_preset(manifest, state, _PRESET_KEYS[raw])
    if raw.startswith("h:"):
        chosen = [t.strip() for t in raw[2:].split(",") if t.strip()]
        valid = tuple(h for h in HOST_IDS if h in chosen and state.available_hosts.get(h, False))
        if not valid:
            return replace(state, notice="未选中任何可用宿主，保持原目标宿主")
        return replace(state, target_hosts=valid, notice=f"目标宿主已更新：{', '.join(valid)}")

    updated = state
    invalid: list[str] = []
    for token in raw.replace("，", ",").split(","):
        tok = token.strip()
        if not tok:
            continue
        if tok.isascii() and tok.isdigit():
            idx = int(tok)
            if 1 <= idx <= len(state.all_ids):
                updated = _toggle_component(manifest, updated, state.all_ids[idx - 1])
                continue
        invalid.append(tok)
    if invalid:
        return replace(updated, notice=f"忽略无效输入：{', '.join(invalid)}")
    return updated


def compute_setup_diff(
    manifest: KitManifest,
    state: SetupSessionState,
    doctor_report: DoctorReport,
    host_configs: Mapping[HostId, HostConfigResult],
    cli_versions: Mapping[str, str | None],
) -> SetupDiff:
    """Compute dependency-closed install/remove plan for current setup selection."""
    blocked = _check_preflight_gate("setup", tuple(sorted(state.checked)), state.target_hosts, doctor_report)
    if blocked is not None:
        return SetupDiff(
            kit_version=manifest.kit_version,
            target_hosts=state.target_hosts,
            skipped_hosts=state.skipped_hosts,
            proceed=False,
            exit_code=blocked.exit_code,
            error_code=blocked.error_code,
            message=blocked.message,
        )

    hosts_changed = bool(state.initial_hosts) and state.target_hosts != state.initial_hosts
    recompute_all = state.preset_applied or hosts_changed
    to_remove = tuple(
        cid
        for cid in state.all_ids
        if cid not in state.checked and (recompute_all or cid in state.initial_checked or cid in state.touched_ids)
    )
    to_add_raw = tuple(
        cid
        for cid in state.all_ids
        if cid in state.checked and (recompute_all or cid not in state.initial_checked or cid in state.touched_ids)
    )
    to_add_ordered = resolve_selection(manifest, plugins=to_add_raw).ordered_ids if to_add_raw else ()

    add_plan = (
        plan_plugin_install(
            manifest,
            doctor_report,
            ordered_ids=to_add_ordered,
            target_hosts=state.target_hosts,
            skipped_hosts=state.skipped_hosts,
            host_configs=host_configs,
            cli_versions=cli_versions,
            action="setup",
        )
        if to_add_ordered
        else None
    )
    rm_plan = (
        plan_plugin_remove(
            manifest,
            doctor_report,
            requested_ids=to_remove,
            target_hosts=state.target_hosts,
            skipped_hosts=state.skipped_hosts,
            host_configs=host_configs,
        )
        if to_remove
        else None
    )

    add_ops = add_plan.plugin_ops if add_plan is not None else ()
    rm_ops = rm_plan.plugin_ops if rm_plan is not None else ()
    manual_steps = (add_plan.manual_cli_steps if add_plan is not None else ()) + (
        rm_plan.manual_cli_steps if rm_plan is not None else ()
    )
    notes: list[str] = []
    for plan in (rm_plan, add_plan):
        if plan is not None:
            for note in plan.post_install_notes:
                if note not in notes:
                    notes.append(note)

    if not add_ops and not rm_ops and not manual_steps:
        msg = "当前选择与本机现状一致（幂等零变更）"
    else:
        msg = f"待执行：+{len(add_ops)} 新增 · -{len(rm_ops)} 移除 · {len(manual_steps)} 项 Python CLI 核对"
    return SetupDiff(
        kit_version=manifest.kit_version,
        target_hosts=state.target_hosts,
        skipped_hosts=state.skipped_hosts,
        to_add=to_add_ordered,
        to_remove=to_remove,
        add_ops=add_ops,
        remove_ops=rm_ops,
        manual_cli_steps=manual_steps,
        post_install_notes=tuple(notes),
        proceed=True,
        exit_code=EXIT_OK,
        message=msg,
    )


def render_setup_screen(
    manifest: KitManifest,
    state: SetupSessionState,
    status_report: StatusReport,
    *,
    use_ansi: bool,
) -> str:
    """Render the `kelva setup` selection or host-picker screen."""
    rows_by_id = {row.id: row for row in status_report.components}
    c_cyan = "\033[36m" if use_ansi else ""
    c_green = "\033[32m" if use_ansi else ""
    c_red = "\033[31m" if use_ansi else ""
    c_dim = "\033[2m" if use_ansi else ""
    c_reset = "\033[0m" if use_ansi else ""

    host_bits = [
        f"{h} {'✓' if (h in state.target_hosts and state.available_hosts.get(h)) else '✗'}"
        for h in HOST_IDS
    ]
    lines = [
        f"{c_cyan}Kelva 交互式组件向导（v{manifest.kit_version}）{c_reset} · 宿主目标：{'  '.join(host_bits)}",
        "─" * 78,
    ]
    if state.mode == "hosts":
        lines.append("选择目标宿主（缺失 CLI 的宿主不可选）：")
        for idx, host in enumerate(HOST_IDS):
            pointer = "❯" if idx == state.host_cursor else " "
            avail = state.available_hosts.get(host, False)
            mark = "✓" if host in state.target_hosts else " "
            hint = "可用" if avail else "缺失 CLI（不可选）"
            lines.append(f"{pointer} [{mark}] {host:<8} {hint}")
        lines.append("─" * 78)
        lines.append("↑/↓ 移动  Space 切换  Enter/h/b 返回组件区  q 取消")
        if state.notice:
            lines.append(f"提示：{state.notice}")
        return "\n".join(lines)

    to_add = [c for c in state.all_ids if c in state.checked and (state.preset_applied or c not in state.initial_checked)]
    to_rm = [c for c in state.all_ids if c in state.initial_checked and c not in state.checked]
    comp_map = manifest.component_map()

    for idx, cid in enumerate(state.all_ids):
        row = rows_by_id.get(cid)
        comp = comp_map[cid]
        is_cli = comp.install is not None and comp.install.driver == "python_cli"
        pointer = f"{c_cyan}❯{c_reset}" if (use_ansi and idx == state.cursor) else ("❯" if idx == state.cursor else " ")
        checked = cid in state.checked
        box = f"{c_green}[✓]{c_reset}" if checked else "[ ]"
        if checked and cid not in state.initial_checked:
            tag = f"{c_green}+将新增{c_reset}" if not is_cli else "手工CLI"
        elif not checked and cid in state.initial_checked:
            tag = f"{c_red}-将移除{c_reset}" if not is_cli else "手工卸载"
        elif is_cli:
            tag = "已检测到 CLI" if (row and row.cli_state == "cli_present") else "CLI未装"
        else:
            tag = "已配置启用" if checked else "未选中"
        prof = "/".join(row.profiles) if (row and row.profiles) else "-"
        summary = (row.summary if row else comp.summary) or "-"
        prefix = f"{idx + 1}." if not use_ansi else ""
        lines.append(f"{pointer} {prefix}{box} {cid:<14} {c_dim}{prof:<18}{c_reset} {tag}  {summary}")

    lines.append("─" * 78)
    lines.append(f"待变更：+{len(to_add)} 勾选新增 · -{len(to_rm)} 取消移除")
    if use_ansi:
        lines.append("↑/↓ 移动  Space 勾选  l/s/f 预设(lite/standard/full)  h 选宿主  Enter 预览确认  q 取消")
    else:
        lines.append("输入编号切换（如 4,5）· l/s/f 预设 · h:agy,claude 选宿主 · 回车预览确认 · q 取消")
    if state.notice:
        lines.append(f"提示：{state.notice}")
    return "\n".join(lines)


def render_setup_confirm(diff: SetupDiff, *, use_ansi: bool) -> str:
    """Render the confirmation preview page with explicit default-N prompt."""
    c_cyan = "\033[36m" if use_ansi else ""
    c_green = "\033[32m" if use_ansi else ""
    c_red = "\033[31m" if use_ansi else ""
    c_reset = "\033[0m" if use_ansi else ""

    lines = [
        f"{c_cyan}Kelva setup · 变更执行预览（尚未写入任何文件）{c_reset}",
        f"目标宿主：{', '.join(diff.target_hosts)} · 锁清单：kelva.json v{diff.kit_version}",
        "─" * 78,
    ]
    if diff.add_ops:
        lines.append(f"{c_green}+ 将新增安装（{len(diff.add_ops)} 项宿主操作）{c_reset}")
        for op in diff.add_ops:
            lines.append(f"  [{op.host}] {op.component_id} @ {op.commit[:7]}")
            for cmd in op.expected_commands:
                lines.append(f"    $ {cmd}")
    if diff.remove_ops:
        lines.append(f"{c_red}- 将卸载移除（{len(diff.remove_ops)} 项宿主操作）{c_reset}")
        for op in diff.remove_ops:
            lines.append(f"  [{op.host}] {op.component_id}")
            for cmd in op.expected_commands:
                lines.append(f"    $ {cmd}")
    if diff.manual_cli_steps:
        lines.append("Python CLI 手工核对（不自动写全局 bin）：")
        for step in diff.manual_cli_steps:
            lines.append(f"  - {step.component_id} ({step.status}): {step.command}")
    if diff.post_install_notes:
        lines.append("安全提醒：")
        for note in diff.post_install_notes:
            lines.append(f"  - {note}")
    if not diff.has_changes and not diff.manual_cli_steps:
        lines.append("无宿主插件变更需要执行。")
    lines.append("─" * 78)
    lines.append("确认按以上计划执行？[y/N]（默认 N 回车取消 · 按 b 返回重新勾选）")
    return "\n".join(lines)
