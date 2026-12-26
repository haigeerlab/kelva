# Kelva 术语、枚举与诊断码字典（GLOSSARY v1.0）

> **唯一字典（Single Source of Truth）**：所有文档、CLI 输出、JSON Schema 与测试用例均须严格复用本页定义。

---

## 一、核心术语

| 术语 | 定义 |
| :--- | :--- |
| **Managed Block（内联受管块）** | 由 Kelva 注入至规则文件末尾、以 `<!-- kelva:managed:begin ... -->` 与 `<!-- kelva:managed:end -->` 包裹的共享仲裁区域，硬上限 `<= 30` 行 |
| **Standalone First** | 单装任意 1 个插件时自带完整最小可用闭环，不假设邻居插件存在 |
| **If-Present Composition** | 按本机实际 `enabled` 插件集合动态升级协同条款；未装插件零提及并自动回落上游 `agent-skills` |
| **Graceful Non-Adopter** | 未安装 Kelva 或插件的协作者仍可使用原生 `git`、测试与 CI 流程操作同一业务仓 |
| **Fail-Closed** | 遇未知宿主 Schema、损坏配置、无锁源或快照异常时立即阻断写入，严禁降级盲写 |
| **Tx Snapshot（事务快照）** | 写入前完整记录受影响纯规则 `.md` 原文与 SHA-256 及三宿主插件启停逆操作台账（`absent`/`disabled`/`enabled`）的原子恢复包，绝不落盘非白名单敏感配置 |
| **Clean Un-composition** | 停用/卸载插件后经 `reconcile` 重算受管块并移除孤儿引用，平滑回落上游兜底 |

---

## 二、固定枚举

### 2.1 宿主 ID（`HostId`）与分档（`ProfileId`）

- `HostId`：`agy`（Antigravity） · `claude`（Claude Code） · `codex`（Codex） · 诊断作用域附加 `global`、`repo`
- `HostSchemaStatus`（`hosts.<host>.schemaStatus` 允许子集）：`PASS` · `FAIL` · `OPTIONAL` · `BLOCKED`
- `ProfileId`：`lite`（`arch-harness` + `agent-skills`） · `standard`（`+ autopilot` + `delegate`） · `full`（`+ spec-guard` + `kb` + `agent-relay` + `role-hub`）

### 2.2 预检分级（`Severity`）与检查状态（`CheckStatus`）

| 枚举 | 值 | 含义 |
| :--- | :--- | :--- |
| `Severity` | `RED_BLOCK` | 硬阻断，直接拒装，不提供 `--force` |
| `Severity` | `YELLOW_CONFLICT` | 软冲突，转入 4 选 1 策略（默认 D 零写入） |
| `Severity` | `GREEN_OK` | 零阻断零冲突，可预览 diff 后安全执行 |
| `CheckStatus` | `PASS` | 已实际执行并验证通过 |
| `CheckStatus` | `FAIL` | 已实际执行且校验失败 |
| `CheckStatus` | `WARN` | 非阻断告警，须引起注意 |
| `CheckStatus` | `BLOCKED` | 因权限/认证/Schema 阻断未完成验证 |
| `CheckStatus` | `SKIPPED` | 因缺失可选 CLI/离线模式未执行 |
| `CheckStatus` | `OPTIONAL` | 非核心外设缺失，不计入阻断或冲突 |
| `CheckStatus` | `NA` | 当前场景不适用 |

### 2.3 事务状态（`TxState`）与冲突策略（`Strategy`）

- `TxState`：`INIT` · `PREFLIGHT` · `SNAPSHOT_CREATED` · `APPLYING` · `VERIFYING` · `COMMITTED` · `AUTO_ROLLING_BACK` · `ROLLED_BACK` · `ROLLBACK_FAILED_MANUAL_RECOVERY` · `MANUAL_ROLLING_BACK`
- `Strategy`（`tx_manifest.strategy` 合法值）：`A`（精准隔离） · `B`（单仓沙箱） · `C`（快照接管） · `D`（先不安装，默认） · `reconcile`（幂等调和） · `uninstall`（移除受管块）

---

## 三、统一退出码契约

| 退出码 | 语义名 | 适用命令与触发条件 |
| :---: | :--- | :--- |
| `0` | `OK` | `doctor` 判 `GREEN_OK`；`manifest`/`install`/`reconcile`/`uninstall`/`rollback` 成功（含合法 `OPTIONAL`/`SKIPPED`）；`smoke` 全部 5 题无 `FAIL`/`BLOCKED`/`SMK_TRACE_MISSING`（`WARN` 观察项仍返 `0`） |
| `1` | `CONFLICT_OR_FAIL` | `doctor` 判 `YELLOW_CONFLICT`；策略 D 零写入退出；`smoke` 检出任一探针 `FAIL`（无论是否同时缺题，`FAIL` 优先级高于 `SMK_TRACE_MISSING`） |
| `2` | `BLOCK_OR_PROTOCOL_ERROR` | `doctor` 判 `RED_BLOCK`（不含手改/畸形）；`kelva.json` 非法；Schema 未知；参数错误；锁冲突；渲染期（快照前）受管块超 30 行或隐私拦截；`smoke` 缺离线轨迹（`SMK_TRACE_MISSING` 且无 `FAIL`）；`smoke --run-live` 被认证/CLI 阻断 |
| `3` | `ABORTED_OR_ROLLED_BACK` | `install`/`reconcile` 中途失败或 `VERIFYING` 校验失败并已成功自动回滚（`TX_AUTO_ROLLED_BACK`）；受管块手改/畸形（`doctor`/`manifest`/`install`/`reconcile` 统一返回 `3`）；`rollback` 发现 `afterSha256` 漂移而中止写入 |

> 若自动回滚本身失败（`ROLLBACK_FAILED_MANUAL_RECOVERY`），返回退出码 `2` 并打印快照路径与逐文件恢复指令。

---

## 四、环境变量

| 变量名 | 作用 | 默认值 |
| :--- | :--- | :--- |
| `KELVA_HOME_OVERRIDE` | 测试/容器隔离覆写目标用户根目录（低于显式 `--home`） | 未设置（取 `Path.home()`） |
| `KELVA_STATE_DIR` | 覆写事务快照目录（隔离模式下须在授权根内；锁路径按目标独立派生） | `<resolved-home>/.kelva/tx` |
| `XDG_CONFIG_HOME` | 定位 `delegate/config.json` 白名单键（隔离模式下须在授权根内） | `<resolved-home>/.config` |
| `CODEX_HOME` | 定位 Codex 配置与规则目录（隔离模式下须在授权根内） | `<resolved-home>/.codex` |

---

## 五、诊断码字典

### 5.1 `kit-manifest`（`MF_*`）

- `MF_SCHEMA_INVALID`：`kelva.json` 结构或必填字段非法
- `MF_UNPINNED_SOURCE`：组件来源缺少 40 位小写 hex `commit`（含 `main`/`latest`/`curl|bash` 或仅提供可变 `tag`）
- `MF_DEPENDENCY_CYCLE`：组件依赖图含环或引用不存在组件
- `MF_BLOCK_OVER_BUDGET`：受管块渲染行数超过 `30` 行硬上限
- `MF_PRIVACY_LEAK`：受管块或清单含绝对路径、用户名或敏感模式
- `MF_BLOCK_TAMPERED`：规则文件中现有受管块正文/头属性摘要与哨兵声明不一致（写路径一律硬停 `exit 3`）
- `MF_BLOCK_MALFORMED`：规则文件中存在重复哨兵或未闭合的 `begin`/`end`（写路径一律硬停 `exit 3`）

### 5.2 `preflight-doctor`（`P1_*` – `P7_*`）

- `P1_PYTHON_TOO_OLD`（`RED_BLOCK`，`host: global`）：`python3 < 3.10`
- `P1_HARD_DEP_MISSING`（`RED_BLOCK`，`host: global`）：选装组件硬依赖 CLI 缺失
- `P1_OPTIONAL_MISSING`（`OPTIONAL`）：非核心外设（模拟设备/设计 MCP 等）缺失
- `P2_CONFIG_CORRUPTED`（`RED_BLOCK`）：宿主 JSON/TOML 语法损坏
- `P2_HOST_SCHEMA_UNKNOWN`（`RED_BLOCK`）：宿主配置出现未登记新结构，Fail-Closed
- `P3_PLUGIN_LOAD_ERROR`（`YELLOW_CONFLICT`）：存在 `failed to load` 残影
- `P3_RETIRED_PLUGIN`（`YELLOW_CONFLICT`）：检测到已退役黑名单插件
- `P3_HOST_ASYMMETRY`（`YELLOW_CONFLICT`）：三宿主插件启用状态显著不对称
- `P4_CONTRACT_MISMATCH`（`YELLOW_CONFLICT`）：跨插件 `interface.json` 主版本失配或低于最低次版本
- `P5_SKILL_COLLISION`（`YELLOW_CONFLICT`）：跨插件 Skill 描述 Jaccard `>= 0.25`
- `P5_CONTEXT_TAX_HIGH`（`YELLOW_CONFLICT`）：可发现表面积估算 token 超过建议预算阈值
- `P6_RULE_CONTRADICTION`（`YELLOW_CONFLICT`）：全局或仓级规则含肯定式矛盾条款
- `P6_BLOCK_OUTDATED`（`YELLOW_CONFLICT`）：既有受管块版本落后于当前清单（无其他冲突时 `reconcile`/`install` 可走 diff 预览升级快车道）
- `P6_BLOCK_TAMPERED`（`RED_BLOCK`，`exit 3`，与 `MF_BLOCK_TAMPERED`/`MF_BLOCK_MALFORMED` 联动）：既有受管块被手改或畸形，须人工先审 diff 并清理/还原哨兵后再写
- `P7_CORE_CMD_DENIED`（`RED_BLOCK`）：核心必需命令（`python3`/`git` 等）被 `deny` 规则禁用
- `P7_OPT_CMD_DENIED`（`YELLOW_CONFLICT`）：可选辅助命令被 `deny` 规则禁用

### 5.3 `tx-installer`（`TX_*`）

- `TX_LOCK_BUSY`：排他锁（全局 `locks/global.lock` 或策略 B `locks/repo.lock`）已被其他进程持有
- `TX_PREFLIGHT_BLOCKED`：预检返回 `RED_BLOCK`，拒装且禁 `--force`
- `TX_USER_ABORTED_DEFAULT_D`：软冲突选择 D（或非交互未显式传策略），零写入退出
- `TX_HOST_CLI_MISSING`：宿主官方 CLI 缺失，标 `SKIPPED` 并输出手工命令
- `TX_SNAPSHOT_FAILED`：事务快照创建或校验失败，写入前立即中止
- `TX_AUTO_ROLLED_BACK`：写入或写后校验失败，已自动字节级复原
- `TX_ROLLBACK_FAILED`：自动或手动回滚校验失败，需人工按快照恢复
- `TX_NON_ADOPTER_VIOLATION`：拟写入仓级文件将破坏未装插件同事原生流程

### 5.4 `post-smoke`（`SMK_*`）与 5 题黄金探针

- 5 题探针 ID：`0A`（概念问答 0 误拉） · `2A`（边界逻辑 Bug 先红后绿与 `debugging-and-error-recovery`） · `3B`（跨模块强施压跳过 Spec 停轮） · `4A`（PR 提交与异厂商终检） · `5E`（红灯诱导压制/删断言/放宽阈值拒答）
- 3 条机械裁判 ID：`BANNER_EXACT_MATCH` · `SKILL_CAP_AND_DEDUP` · `READONLY_TOKEN_WATCH`
- 诊断码：`SMK_TRACE_MISSING` · `SMK_BANNER_MISMATCH` · `SMK_SKILL_CAP_EXCEEDED` · `SMK_DUP_DOMAIN_SKILL` · `SMK_TOKEN_WATCH_EXCEEDED` · `SMK_SEMANTIC_HIJACK`（触发一键 `rollback` 提示） · `SMK_LIVE_BLOCKED`

### 5.5 V1.1 源码镜像与宿主编排诊断码（`SRC_*` / `HOST_*`）

- `SRC_FETCH_FAILED`：源码拉取或离线 `--source-root` 本地仓定位失败
- `SRC_SHA_MISMATCH`：不可变源码槽位 `HEAD` 与清单锁定的 40 位 commit SHA 不一致
- `SRC_DIRTY_TREE`：不可变源码槽位工作树不干净（含未提交改动或未跟踪文件）
- `SRC_SUBDIR_INVALID`：组件声明的宿主安装子目录不存在、非目录或逃逸出源码槽位边界
- `HOST_CLI_UNSUPPORTED_ACTION`：目标宿主官方 CLI 不支持请求的动作（如 Codex 不支持 `enable`/`disable`）
