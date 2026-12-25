# ADR-001：纯标准库运行时与对既有 7 插件零侵入独立建仓

- **Status**: `Accepted`
- **Date**: 2026-12-25

## Context

现有 7 个核心插件仓（`autopilot-hub` / `arch-harness` / `spec-guard-plugin` / `delegate-plugin` / `kb-plugin` / `agent-relay` / `role-hub`）处于冻结或稳定维护期。跨机迁移工具需要面对全新裸机环境、容器与虚拟机，并确保不破坏现有生态边界。

## Decision

1. 独立建立轻量工具仓 `haigeerlab/kelva`，零改动既有 7 个核心插件源码与内部运行态目录。
2. 运行时锁定 `Python >= 3.10` 纯标准库，零三方运行依赖。
3. 参考 `arch-harness-bench/tools/harness_audit/` 算法思路（表面积、Jaccard 碰撞、轨迹归一化）在 Kelva 内独立实现，保持零跨仓运行时耦合。

## Alternatives Considered

- **并入 `autopilot-hub` 或 `arch-harness`**：违背 `BOUNDARIES.md` 单一职责边界，污染冻结底座。
- **使用 Node/TypeScript 或引入 `PyYAML`/`jsonschema` 依赖**：裸机迁移工具本身增加安装前置门槛，违背轻量化与零依赖初衷。

## Consequences

- 正面：任意装有 `Python >= 3.10` 的 macOS/Linux 机器与无网容器均可零安装依赖直接运行，对既有 7 插件零回归风险。
- 负面：在 `Python 3.10` 上缺少内置 `tomllib`，须为 `.codex/config.toml` 提供兼容真实引号表头/点号键/无关段多行数组与字符串的严格回退解析器（对齐 `autopilot-hub/core/lifecycle.py` 已验证方案）；同时需独立维护少量纯逻辑算法而非直接跨仓 import。
