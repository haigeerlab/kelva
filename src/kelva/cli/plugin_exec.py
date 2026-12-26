"""Shared L3 executor for host plugin CLI operations under a single global lock."""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Callable, Sequence

from kelva.adapters.fs_safe import IsolatedRoots
from kelva.adapters.host_cli import (
    run_host_plugin_action,
    run_host_plugin_install,
    run_host_plugin_uninstall,
)
from kelva.adapters.ownership_store import load_ownership_ledger, save_ownership_records, validate_ownership_ledger
from kelva.adapters.source_cache import ensure_source_slot
from kelva.adapters.tx_store import acquire_scope_lock
from kelva.cli.common import emit_json
from kelva.core.manage_models import HostPluginOp, OwnershipRecord
from kelva.core.manager import format_host_plugin_selector
from kelva.core.models import KelvaError, KitManifest
from kelva.core.redact import redact_text


def persist_records_safe(
    roots: IsolatedRoots,
    records: tuple[OwnershipRecord, ...],
    recovery_lines: list[str],
    context: str,
) -> bool:
    """Persist ownership records atomically, keeping completed host ops visible on error."""
    if not records:
        return True
    try:
        save_ownership_records(roots, records)
        return True
    except (KelvaError, OSError) as exc:
        recovery_lines.append(f"所有权台账写入失败（{context}）：{exc}；请核对已完成宿主变更后重跑 status")
        return False


def execute_plugin_ops(
    roots: IsolatedRoots,
    manifest: KitManifest,
    plugin_ops: Sequence[HostPluginOp],
    *,
    source_root: Path | None,
    replace_existing_reasons: frozenset[str] = frozenset(),
    fail_on_missing_slot: bool = False,
    locked_plan_guard: Callable[[list[OwnershipRecord]], Sequence[HostPluginOp]] | None = None,
) -> tuple[bool, list[OwnershipRecord], list[dict[str, object]], list[str]]:
    """Run ordered host plugin operations under ONE global lock without fake rollback."""
    comp_map = manifest.component_map()
    all_records: list[OwnershipRecord] = []
    op_results: list[dict[str, object]] = []
    recovery_lines: list[str] = []
    had_failure = False

    with acquire_scope_lock(roots, "global", None):
        # Validate ledger path & existing contents BEFORE mutating any host plugin state.
        validate_ownership_ledger(roots)
        existing_ledger = load_ownership_ledger(roots)
        effective_ops = list(locked_plan_guard(existing_ledger)) if locked_plan_guard is not None else list(plugin_ops)
        mkt_by_key: dict[tuple[str, str], OwnershipRecord] = {
            (r.host, r.name): r for r in existing_ledger if r.kind == "marketplace"
        }
        for op in effective_ops:
            comp = comp_map[op.component_id]
            if op.action == "install":
                slot_res = ensure_source_slot(roots, comp, hosts=(op.host,), source_root=source_root)
                if slot_res.status == "SKIPPED" or slot_res.slot_dir is None:
                    if fail_on_missing_slot:
                        op_results.append(
                            {
                                "host": op.host,
                                "componentId": op.component_id,
                                "action": op.action,
                                "status": "FAIL",
                                "detail": f"source_slot_unavailable:{slot_res.detail}",
                            }
                        )
                        had_failure = True
                        break
                    op_results.append(
                        {
                            "host": op.host,
                            "componentId": op.component_id,
                            "action": op.action,
                            "status": "SKIPPED",
                            "detail": slot_res.detail,
                        }
                    )
                    continue
                replace_existing = op.reason in replace_existing_reasons
                mkt_name = op.marketplace_name or comp.id
                expected_mkt = mkt_by_key.get((op.host, mkt_name)) if replace_existing else None
                res = run_host_plugin_install(
                    op.host,
                    comp,
                    slot_res.slot_dir,
                    isolated_roots=roots,
                    replace_existing=replace_existing,
                    expected_marketplace_record=expected_mkt,
                )
                all_records.extend(res.ownership_records)
                ledger_ok = persist_records_safe(roots, res.ownership_records, recovery_lines, f"{op.host}:{op.component_id}")
                for rec in res.ownership_records:
                    if rec.kind == "marketplace":
                        mkt_by_key[(rec.host, rec.name)] = rec
                op_results.append(
                    {
                        "host": op.host,
                        "componentId": op.component_id,
                        "action": op.action,
                        "status": res.status,
                        "detail": res.detail,
                        "commandsRun": list(res.commands_run),
                    }
                )
                if res.status == "FAIL" or not ledger_ok:
                    had_failure = True
                    if res.manual_command:
                        recovery_lines.append(f"恢复建议（{op.host}:{op.component_id}）：{res.manual_command}")
                    break
            elif op.action == "enable":
                selector = format_host_plugin_selector(op.host, comp)
                res_en = run_host_plugin_action(op.host, "enable", selector, isolated_roots=roots)
                op_results.append(
                    {
                        "host": op.host,
                        "componentId": op.component_id,
                        "action": op.action,
                        "status": res_en.status,
                        "detail": res_en.detail,
                    }
                )
                if res_en.status == "FAIL":
                    had_failure = True
                    if res_en.manual_command:
                        recovery_lines.append(f"恢复建议（{op.host}:{op.component_id}）：{res_en.manual_command}")
                    break
            elif op.action == "uninstall":
                res_un = run_host_plugin_uninstall(op.host, comp, isolated_roots=roots)
                all_records.extend(res_un.ownership_records)
                ledger_ok = persist_records_safe(roots, res_un.ownership_records, recovery_lines, f"{op.host}:{op.component_id}")
                op_results.append(
                    {
                        "host": op.host,
                        "componentId": op.component_id,
                        "action": op.action,
                        "status": res_un.status,
                        "detail": res_un.detail,
                        "commandsRun": list(res_un.commands_run),
                    }
                )
                if res_un.status == "FAIL" or not ledger_ok:
                    had_failure = True
                    if res_un.manual_command:
                        recovery_lines.append(f"恢复建议（{op.host}:{op.component_id}）：{res_un.manual_command}")
                    break

    return had_failure, all_records, op_results, recovery_lines


def emit_manage_result(
    *,
    action: str,
    exit_code: int,
    error_code: str | None,
    message: str,
    op_results: list[dict[str, object]],
    records: list[OwnershipRecord],
    manual_steps: list[dict[str, object]],
    skipped_hosts: tuple[str, ...],
    post_install_notes: tuple[str, ...],
    tx_result: dict[str, object] | None,
    recovery_lines: list[str],
    as_json: bool,
    extra_fields: dict[str, object] | None = None,
    extra_notes: Sequence[str] = (),
) -> int:
    """Emit structured JSON or concise Chinese summary for manage/setup/upgrade executions."""
    if as_json:
        payload: dict[str, object] = {
            "schema": "kelva.manage_result/v1",
            "action": action,
            "exitCode": exit_code,
            "message": redact_text(message),
            "pluginOps": op_results,
            "ownershipRecords": [rec.to_dict() for rec in records],
            "manualCliSteps": manual_steps,
            "skippedHosts": list(skipped_hosts),
            "postInstallNotes": list(post_install_notes),
            "txResult": tx_result,
        }
        if extra_fields:
            payload.update(extra_fields)
        if error_code is not None:
            payload["errorCode"] = error_code
        emit_json(payload)
    else:
        print(redact_text(message))
        for item in op_results:
            print(f"  - [{item['host']}] {item['componentId']} ({item['action']}): {item['status']} ({item['detail']})")
        for step in manual_steps:
            print(f"  - CLI {step['componentId']} ({step['status']}): {step['command']}")
        for note in extra_notes:
            print(f"  - {note}")
        for note in post_install_notes:
            print(f"  - 提醒：{note}")
    for line in recovery_lines:
        print(line, file=sys.stderr)
    return exit_code
