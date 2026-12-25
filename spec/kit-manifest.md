# Module Spec: `kit-manifest`（M1）

> 对齐 [CAPABILITY-MAP.md](./CAPABILITY-MAP.md)、[CONTRACTS.md](../docs/CONTRACTS.md) 与 [GLOSSARY.md](../docs/GLOSSARY.md)。

## 1. Objective

提供零 I/O 的声明式清单解析、供应链锁版本校验、组合解析与内联受管块确定性渲染引擎，支撑 `Standalone First`（单装可用）与 `If-Present Composition`（多装自动组合）。

## 2. Boundary & Provided Interfaces

全部函数位于 `src/kelva/core/manifest.py`、`managed_block.py`、`redact.py`，严禁 I/O：

- `parse_manifest(raw: dict) -> KitManifest`：校验 `schemaVersion == 1`、未知字段拒绝、来源强制锁 40 位 hex `commit`（`tag` 仅可读标注；拒 `main`/`latest`/`curl|bash`）、拓扑无环校验。
- `resolve_selection(manifest, *, profile: str | None = None, plugins: tuple[str, ...] = ()) -> ResolvedSelection`：解析 `lite`/`standard`/`full` 或任意单插件/子集选装，自动展开必选依赖。
- `render_managed_block(manifest, effective_state: EffectiveHostState, host: HostId, profile_label: str) -> ManagedBlock`：`effective_state` 显式区分 `active_ids`（仅已启用且契约兼容）、`degraded_ids`（已启用但契约失配，须按回落渲染，**不得进入 `active_ids`**）与 `available_fallbacks`；渲染带哨兵与 16 位 `version+profile+LF正文` `sha256` 指纹的受管块（含 `text`, `line_count`, `sha256`, `version`, `profile_label`）。
- `inspect_managed_block(content: str) -> BlockInspection`：定位现有受管块（状态：`ABSENT` / `CLEAN` / `TAMPERED` / `MALFORMED`），检测多组哨兵、未闭合哨兵及正文或头属性指纹不符。
- `replace_managed_block(content: str, block: ManagedBlock | None) -> str`：仅当状态为 `ABSENT` 或 `CLEAN` 时幂等追加/替换/移除（`block=None`），保留哨兵外全部原文（含用户原有尾部空行、无末尾换行与 CRLF 风格）；非 `ABSENT`/`CLEAN` 状态**必抛** `MF_BLOCK_TAMPERED` / `MF_BLOCK_MALFORMED` 异常并附 `BlockInspection`。

## 3. Hard Invariants

1. **未装零提及**：输出正文严禁包含任何不在 `effective_state.active_ids` 中的自研插件 ID。
2. **体量硬预算**：`line_count <= 30`（含 `begin`/`end` 哨兵），超限抛 `MF_BLOCK_OVER_BUDGET`。
3. **零隐私泄漏**：内置 `redact.assert_no_private_leak()` 拦截 `/Users/`、`/home/`、`C:\` 与已知密钥模式，命中抛 `MF_PRIVACY_LEAK`。
4. **字节确定性**：同 `manifest` + 同 `effective_state` + 同 `host` 输出 `sha256` 严格恒定。

## 4. Acceptance Criteria & CLI

- `kelva manifest validate [--manifest <path>] [--json]`
- `kelva manifest render [--manifest <path>] [--profile <p>] --plugins <id[,id...]> [--degraded <ids>] [--fallbacks <ids>] --host <agy|claude|codex> [--json]`
- 负例：缺 40 位 `commit` → `MF_UNPINNED_SOURCE`（`exit 2`）；环依赖 → `MF_DEPENDENCY_CYCLE`（`exit 2`）；超 30 行 → `MF_BLOCK_OVER_BUDGET`（`exit 2`）；手改块正文或头属性 → `TAMPERED`（`MF_BLOCK_TAMPERED`，`exit 3`）；多组/未闭合哨兵 → `MALFORMED`（`MF_BLOCK_MALFORMED`，`exit 3`）。
