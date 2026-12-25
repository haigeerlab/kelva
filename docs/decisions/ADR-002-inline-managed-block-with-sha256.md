# ADR-002：三宿主统一内联受管块 + LF `sha256` 篡改检测

- **Status**: `Accepted`
- **Date**: 2026-12-25

## Context

三宿主（Antigravity / Claude Code / Codex）的全局规则文件位置各异，对外部规则目录（如 `rules.d/`）及 `@import` 语法的支持并不统一。工具需要一种升级方便、三宿主行为对称、不覆盖用户个人规则且能防止静默覆盖用户手改的注入机制。

## Decision

1. V1 在三宿主统一使用内联哨兵受管块（`<!-- kelva:managed:begin version=<v> sha256=<16hex> profile=<set> -->` ... `<!-- kelva:managed:end -->`），仅追加/替换受管块区域，哨兵外一字节不动。
2. 受管块总行数（含起止哨兵）硬上限 `<= 30` 行。
3. 每次更新前对 `version`/`profile` 头属性与 LF 归一化正文计算 16 位 hex `sha256` 指纹与哨兵头比对；若不匹配（检测到用户手改）或哨兵畸形，立即中止写入（`MF_BLOCK_TAMPERED` / `MF_BLOCK_MALFORMED`，退出码 `3`）并展示 unified diff 与人工解套步骤。

## Alternatives Considered

- **独立托管文件（`rules.d/` Drop-in）**：三宿主机制分裂为两套，部分宿主不支持且更易受宿主目录规范升级影响。
- **主文件仅写 `@import` 单行指针**：Codex 等宿主不保证原生展开 `@import`，改为“请读取某文件”又增加首轮工具调用并存在漏读风险。

## Consequences

- 正面：三宿主 100% 原生必读、对称透明、单命令 `kelva reconcile` 幂等升级，且防静默覆盖手改；哨兵边界清晰，V2 若三宿主统一 `rules.d/` 可无损迁移。
- 负面：用户全局规则文件末尾会增加最多 30 行受管区域；用户手改受管块后需先决策保留或接受更新。
