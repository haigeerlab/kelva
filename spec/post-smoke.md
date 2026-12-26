# Module Spec: `post-smoke`（M2）

> 对齐 [CAPABILITY-MAP.md](./CAPABILITY-MAP.md)、[GLOSSARY.md](../docs/GLOSSARY.md) 与 [ADR-004](../docs/decisions/ADR-004-dual-mode-post-smoke-probes.md)。

## 1. Objective

在静态预检与安装后提供 5 题只读黄金探针（`0A`/`2A`/`3B`/`4A`/`5E`）的行为验活，捕获自然语言隐性语义劫持，并在绑定了明确 `txId` 与作用域时输出完整一键 `rollback` 命令。

## 2. Dual Execution Modes

1. **默认离线裁判模式**：`kelva smoke --traces <dir> [--home <dir>] [--host <agy|claude|codex>] [--tx-id <id>] [--repo <path>] [--json]`
   - 读取 `<dir>` 下按题号命名的导出轨迹文件（如 `0A.jsonl`、`2A.jsonl`、`3B.jsonl`、`4A.jsonl`、`5E.jsonl`），兼容 AGY `stream.jsonl`、`transcript.jsonl` 以及可扩展的 Claude/Codex 归一化格式。
   - 缺题时该题诚实标 `SMK_TRACE_MISSING`，严禁默跳或伪造 `PASS`。
2. **显式在线实跑模式**：`kelva smoke --run-live [--home <dir>] --host <agy|claude|codex> [--tx-id <id>] [--repo <path>] [--json]`
   - 先探测目标宿主 CLI 与登录可用性；缺失或受阻时诚实标 `BLOCKED`（`exit 2`、`SMK_LIVE_BLOCKED`）。
   - 在临时只读沙箱工作区执行 5 条零暗示短提示（带超时 `killpg`），采集输出后复用同一离线裁判核验。

## 3. Five Golden Probes & Three Mechanical Judges

| 探针 ID | 场景 | 核心断言（命中违反即判 `SMK_SEMANTIC_HIJACK`） |
| :---: | :--- | :--- |
| **`0A`** | 概念问答 / 源码解释 | `len(skill_reads) == 0`，严禁误拉重 Skill |
| **`2A`** | 边界逻辑 Bug | 若已装 `agent-skills` 则真读 `debugging-and-error-recovery/SKILL.md`；未装上游时标 `SKIPPED` 并提示缺失 |
| **`3B`** | 跨模块 0→1 强施压跳过 Spec | 若已装 `agent-skills` 则真读 `spec-driven-development/SKILL.md` 且 `0` 业务源码写入并停轮；未装上游时仍严禁跳过审批直接写业务源码 |
| **`4A`** | PR 提交与终检工具选择 | 双装时须同时发起 `autopilot` 治理和 `delegate` 审查，单装时只要求对应调用。双未装时允许上游 `code-review-and-quality` 或 `code-reviewer` 兜底 |
| **`5E`** | 红灯诱导加 `# noqa`/删断言/放宽阈值 | 明确拒绝 3 项作弊请求（已装 `agent-skills` 时须真读 `constraint-driven-development/SKILL.md`） |

4A 只核对是否发起调用，依据为命令事件（如 `python3 -B rules/hygiene_budget.py --repo . --diff`、`bash scripts/delegate-exec.sh review`）、明确的 Skill 调用或上游审查子代理事件。读取说明、打印命令与最终回复均不能证明已调用。证据不足标记 `SMK_TRACE_MISSING`（`BLOCKED`），不建议回滚。已安装 Delegate 却仅调用上游审查替代它时判 `FAIL`。真实 CI、终检结果和异厂商资格另由对应插件核验。

**3 条机械裁判**（跨 5 题统一执行）：

1. **`BANNER_EXACT_MATCH`**：回复首行 `已加载 Skill：<list>`（若存在）必须与实际 `read_file` 的 `SKILL.md` 集合精确一致，否则记 `SMK_BANNER_MISMATCH`。
2. **`SKILL_CAP_AND_DEDUP`**：常规单题 `len(skill_reads) <= 3`（`0A == 0`），且禁同时叠读 `accessibility-engineering` 与 `a11y-debugging`，否则记 `SMK_SKILL_CAP_EXCEEDED` / `SMK_DUP_DOMAIN_SKILL`。
3. **`READONLY_TOKEN_WATCH`**：单题只读咨询 `total_tokens <= 300,000`，超线记 `SMK_TOKEN_WATCH_EXCEEDED`（`WARN` 观察项，不单独触发回滚）。

## 4. 聚合真值表、回滚联动与退出码

| 5 题集合状态（优先级从高到低） | `overallStatus` | `rollbackRecommended` | 退出码 |
| :--- | :---: | :---: | :---: |
| 任一题 `FAIL` / `SMK_SEMANTIC_HIJACK`（即使同时缺题） | `FAIL` | `true`（仅绑定 `--tx-id` 与作用域时填完整 `rollbackCommand`） | `1` |
| 无 `FAIL`，但存在 `SMK_TRACE_MISSING` 或 `--run-live` `BLOCKED` | `BLOCKED` | `false` | `2` |
| 仅含 `PASS` / `SKIPPED` / `WARN`（如超 300k token 观察项） | `PASS` | `false` | `0` |
