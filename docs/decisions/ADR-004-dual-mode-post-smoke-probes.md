# ADR-004：装后 5 题黄金探针采用离线裁判 + 显式在线双模式

- **Status**: `Accepted`
- **Date**: 2026-12-25

## Context

静态 `preflight-doctor` 无法发现「别反问直接写完代码」这类自然语言隐性语义劫持，但在无密钥 CI、Docker 纯净容器或单测中又无法依赖在线 LLM 账号。

## Decision

1. `post-smoke` 采用双模式架构，共享同一套确定性轨迹裁判（`smoke_normalize.py` + `smoke_rules.py`）：
   - **默认离线模式**（`kelva smoke --traces <dir>`）：输入导出的 5 题轨迹文件（`0A`/`2A`/`3B`/`4A`/`5E`），纯离线确定性校验 3 条机械裁判与语义断言。
   - **显式在线模式**（`kelva smoke --run-live --host <agy|claude|codex>`）：仅当用户显式开启时在临时只读沙箱拉起零暗示探针，缺 CLI、缺登录态或受网络阻断时诚实标 `BLOCKED` / `SKIPPED`（退出码 `2`），绝不伪造 `PASS`。
2. 任一核心探针检出语义劫持即返回 `FAIL`（`SMK_SEMANTIC_HIJACK`）；仅在绑定了明确 `txId` 与作用域时输出完整 `kelva rollback` 命令。

## Alternatives Considered

- **仅支持在线实跑**：导致无密钥容器与 CI 无法回归验收，或逼迫开发者 Mock 模型输出造成假绿。
- **仅靠静态正则预检**：无法验证安装后真实会话行为是否被旧规则软劫持。

## Consequences

- 正面：兼顾 CI/容器 100% 确定性可复现与真实环境装后验活能力，杜绝假绿。
- 负面：在线模式仍需用户先在目标机完成对应宿主 CLI 登录态授权，且不同宿主导出轨迹格式演进时需同步维护 `smoke_normalize.py`。
