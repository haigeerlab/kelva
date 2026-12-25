# Module Spec: `preflight-doctor`（M1）

> 对齐 [CAPABILITY-MAP.md](./CAPABILITY-MAP.md)、[CONTRACTS.md](../docs/CONTRACTS.md) 与 [GLOSSARY.md](../docs/GLOSSARY.md)。

## 1. Objective

在不修改目标机或业务仓任何字节的前提下，离线执行 7 大预检探针（P1–P7），输出确定性的三级裁决（`RED_BLOCK` / `YELLOW_CONFLICT` / `GREEN_OK`）、中文《冲突诊断单》与机读 `kelva.doctor_report/v1`。

## 2. Probes Specification

| 编号 | 探针内容 | 关键判定逻辑 | 最高严重级 |
| :--- | :--- | :--- | :---: |
| **P1** | 运行时与 CLI 依赖 | `python3 >= 3.10`；硬依赖缺失阻断；非核心外设标 `OPTIONAL` | `RED_BLOCK` |
| **P2** | 三宿主 Schema 探针 | 白名单提取与严格类型核验（忽略无关顶层键）；语法损坏报 `P2_CONFIG_CORRUPTED`，未知结构报 `P2_HOST_SCHEMA_UNKNOWN`；Python 3.10 下 TOML 兼容真实引号表头/点号键/无关段多行结构；文件缺失视作纯净机 | `RED_BLOCK` |
| **P3** | 启停/残影/退役插件 | 识别 `failed to load` 残影、`retiredBlacklist`、三宿主启停严重不对称 | `YELLOW_CONFLICT` |
| **P4** | 跨插件契约版本 | 按 `interface.json` 主/次版本（或无接口文件组件的 SemVer 范围，读取三宿主 `.antigravity-plugin/.claude-plugin/.codex-plugin/plugin.json`）核验；失配报告「已降级 + 建议升级目标插件」 | `YELLOW_CONFLICT` |
| **P5** | Skill 碰撞与上下文税 | CJK bigram + ASCII 分词计算跨插件 `skills/*/SKILL.md` 描述 Jaccard（`>= 0.25` 告警）并汇总可发现表面积估算 | `YELLOW_CONFLICT` |
| **P6** | 全局与仓级规则对撞 | 扫描三宿主规则文件与可选 `--repo` 下 `AGENTS.md`/`CLAUDE.md`；否定前缀窗仅在句号/分号/换行与转折词（`但`/`不过`/`except`/`unless`/`however`/`but`）处截断（不在逗号/冒号处强切）；检出受管块版本滞后（`P6_BLOCK_OUTDATED`，`YELLOW_CONFLICT`）或手改/畸形（`P6_BLOCK_TAMPERED` / `MF_BLOCK_TAMPERED` / `MF_BLOCK_MALFORMED`，`exit 3`） | `RED_BLOCK`（篡改 `exit 3`）/ `YELLOW_CONFLICT` |
| **P7** | 命令 `deny` 检查 | 仅当 `permissions.deny` 匹配整个可执行文件（如 `git`、`Bash(git:*)`、`Bash(python3:*)`）判 `P7_CORE_CMD_DENIED`；子命令级安全禁令不误报 | `RED_BLOCK` |

## 3. Core Guarantees

1. **绝对只读与默认离线**：严禁调用任何写接口或默认联网；仅显式 `--online` 才调用 `online_check.py` 执行只读版本滞后探测（无网标 `SKIPPED`）。
2. **最小权限读取与防逃逸**：所有读取经 `fs_safe.py`（`Path.resolve()` + `is_relative_to()` 拒越界 symlink）；对 Claude `settings.json` 进程内仅白名单提取 `enabledPlugins` 与 `permissions.deny`（丢弃其余字段），严禁读取凭据、`userSettings` 子树或隐私 `kb`。
3. **人工授权清单**：报告末尾固定附带不可随脚本迁移的最小人工核对项（`gh auth`、异厂商审查后端登录态、浏览器权限）。

## 4. Acceptance Criteria & CLI

- `kelva doctor [--home <dir>] [--repo <path>] [--profile <p> | --plugins <ids>] [--online] [--json]`
- 退出码：`GREEN_OK` → `0`；`YELLOW_CONFLICT` → `1`；`RED_BLOCK` / 协议错误 → `2`；受管块手改/畸形（`P6_BLOCK_TAMPERED` / `MF_BLOCK_TAMPERED` / `MF_BLOCK_MALFORMED`）→ `3`。
- 测试必验：执行前后对隔离 `HOME` 与 `--repo` 全文件树 SHA-256 比对为 **0 字节变化**；否定句正面红线 0 误报。
