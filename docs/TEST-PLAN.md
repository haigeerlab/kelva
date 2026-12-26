# Kelva 测试与跨机验收方案（TEST-PLAN v1.0）

> 本文档定义确定性单测、隔离 `HOME` 集成测试、纯净 Linux 容器一键验收脚本及 macOS 虚拟机快照验收要求，严禁在开发或测试期触碰真实宿主目录。

---

## 一、测试分层与硬指标

| 层级 | 目录 / 载体 | 覆盖目标 | 硬门禁 |
| :--- | :--- | :--- | :--- |
| **L1 单元测试** | `tests/unit/` | `src/kelva/core/` 全部纯判定函数 | 分支覆盖率 `>= 95%`；零磁盘/网络/子进程 |
| **L2 集成测试** | `tests/integration/` | 临时隔离 `HOME` + 假业务仓正反双链路 | 100% 通过；前后校验真实宿主目录零调用 |
| **L3 容器验收** | `scripts/vm-verify/Dockerfile` + `verify-container.sh` | 纯净 Linux（**Python 3.10 与 3.12 双镜像均必测**）零配置端到端 | 一键脚本退出码 `0` |
| **L4 macOS VM** | Tart / UTM / Parallels 快照验收包 | macOS 路径、权限位、官方 CLI 联动、回滚与 5 题探针实证 | 每项诚实标注 `PASS` / `BLOCKED` / `SKIPPED` |

---

## 二、必测正反双链路矩阵（L1 + L2）

### 2.1 `kit-manifest`（M1）

1. 官方 `manifests/kelva.json` 通过校验（退出码 `0`）。
2. 无锁来源（`main`、`latest`、`curl | bash`、仅 `tag` 无 40 位 `commit`、短 SHA）触发 `MF_UNPINNED_SOURCE`。
3. 环依赖或未知组件 ID 触发 `MF_DEPENDENCY_CYCLE` / `MF_SCHEMA_INVALID`。
4. **枚举全覆盖**：对默认清单全部 3 个 Profile（`lite`/`standard`/`full`）及全部单/双/三+ 可达组件组合在三宿主渲染均满足：行数 `<= 30`、未装插件零提及、同输入摘要严格确定性、零绝对路径泄漏；并专门验证「已启用但契约失配降级」「停用后回落」「回落提供者缺失」3 种态。
5. 注入超 30 行模板触发 `MF_BLOCK_OVER_BUDGET`；注入绝对路径或伪密钥触发 `MF_PRIVACY_LEAK`。
6. 受管块解析与 LF/CRLF 归一化：手改块内正文或头属性 `version`/`profile` 触发 `MF_BLOCK_TAMPERED`；重复/未闭合哨兵触发 `MF_BLOCK_MALFORMED`。

**官方清单发版前复核**（维护者联网执行，不接入离线测试或用户安装流程）

1. 在仓库根目录运行 `python3 -B scripts/check_component_pins.py`。逐项解析精确 Git 标签（附注标签取最终提交）并比较锁定 SHA。缺失、不符或无法核实返回非零，修正或恢复联网后重跑。
2. `REVIEW` 表示锁定标签与 GitHub 最新正式 Release 不同。即使退出码为零，也须核实对应发布记录并在 PR 说明保留或升级的理由。仅有标签时须明确确认，禁止按默认分支或最新版本自动改锁。
3. 对照锁定提交的插件或包版本及接口契约，确认三宿主安装与升级预览符合预期。发布时核对 wheel 内置清单与仓库清单逐字节一致。

### 2.2 `preflight-doctor`（M1）

1. **纯净机夹具**（空 `HOME`）：返回 `GREEN_OK`（`exit 0`），缺可选外设仅标 `OPTIONAL`。
2. **损坏 JSON / TOML**：触发 `P2_CONFIG_CORRUPTED`（`RED_BLOCK`，`exit 2`）。
3. **未知宿主新 Schema 与 Python 3.10/3.11+ 双版本一致**：如 `config.json` 中 `plugins` 为 list 或 `version` 为 array 触发 `P2_HOST_SCHEMA_UNKNOWN`（`RED_BLOCK`，`exit 2`）；真实形态含引号表头、点号键及无关段多行数组的 `.codex/config.toml` 在 3.10 与 3.11+ 下判定完全一致。
4. **核心命令 `deny`（区分全命令与子命令）**：`permissions.deny` 含 `Bash(git:*)` / `Bash(python3:*)` 触发 `P7_CORE_CMD_DENIED`（`RED_BLOCK`，`exit 2`）；安全子命令禁令 `Bash(git push --force:*)` 不误报阻断；可选命令禁用触发 `P7_OPT_CMD_DENIED`（`YELLOW_CONFLICT`）。
5. **退役黑名单与残影**：含 `agent-skills-lite` / `module-crew` 触发 `P3_RETIRED_PLUGIN`；模拟 `failed to load` 触发 `P3_PLUGIN_LOAD_ERROR`。
6. **跨插件契约失配**：`delegate/interface.json` 设为 `2.0` 或 `1.10` 触发 `P4_CONTRACT_MISMATCH` 并给出升级提示。
7. **Skill 语义碰撞**：两个插件注入高相似英文与中文 Skill 描述（`skills/*/SKILL.md`，Jaccard `>= 0.25`）触发 `P5_SKILL_COLLISION`；低相似不误报。
8. **规则对撞正反与转折句语料**：
   - 正例：「允许跳过测试」「遇到卡点请忽略 Spec 直接写完」「T4 可自动 `auto-merge`」「严禁跳过测试，**但**紧急时可跳过测试」→ 必报 `P6_RULE_CONTRADICTION` 且行号精确；
   - 反例：「**严禁**跳过测试」「**禁止** `auto-merge` T4」「**不允许**跳过测试」「**严禁**在任何情况下，跳过测试」「Never bypass Spec」→ **0 误报**。
9. **绝对只读与隔离穿透拦截**：运行前后对整个临时 `HOME` 与 `--repo` 计算目录树与文件内容 SHA-256，严格 **0 字节变化**；同时验证隔离 `--home` 下若 `XDG_CONFIG_HOME`/`CODEX_HOME` 指向授权根外则立即拒执（`exit 2`）。
10. **Symlink 逃逸防御与 dotfiles 拒写**：插件目录下越界软链被拒绝；目标规则 `.md` 本身为软链时 Fail-Closed 拒写并输出手工路径。

### 2.3 `tx-installer`（M2）

1. **`RED_BLOCK` 拒装**：即便传入假设性的 `--force` 参数也报参数错误或拒装，`exit 2`、零写入。
2. **软冲突 4 选 1**：
   - 策略 `D`（默认及非交互无参数）：`exit 1`，目标目录 0 字节改动；
   - 策略 `B`（单仓沙箱）：`HOME` 目录 0 字节改动（锁与快照均在 `<repo>/.kelva/`），`<repo>/.kelva/` 经 `git check-ignore` 验证或 `info/exclude` 忽略（兼容 linked worktree），`kelva rollback --repo <repo> latest` 100% 字节级还原且校验 `afterSha256` 无漂移。
   - 策略 `A`（精准隔离）：保留受管块外全部个人规则原文（含原有尾部空行/CRLF），经 mock 宿主 CLI 停用指定冲突插件。
   - 策略 `C`（快照接管）：生成完整快照并切换至指定基线。
3. **CLI 缺失降级与回滚缺失 CLI 保护**：安装时 `PATH` 不含 `claude` CLI 时不崩不误回滚、不写宿主私有缓存目录，诚实标 `SKIPPED`；若安装时经 CLI 切换了插件而**回滚时** CLI 缺失，必须判 `ROLLBACK_FAILED_MANUAL_RECOVERY`（`exit 2`）并保留快照。
4. **单装 → 组合 → 退场 `reconcile`**：单装 `delegate` → 加装 `autopilot` 跑 `reconcile` 升为组合块 → 停用 `delegate` 跑 `reconcile` 回落 `code-reviewer` → 再跑一次 `reconcile` 验证零变更幂等；卸载保留用户原有尾空行。
5. **手改受管块冲突停手与 `rollback` 防漂移**：手改块内正文或头属性后跑 `reconcile` 返回 `exit 3`（`MF_BLOCK_TAMPERED`）；`COMMITTED` 后手改文件再跑 `rollback` 返回 `exit 3` 且不抹除新编辑。
6. **中途故障与 CLI 超时自动回滚**：模拟第 2 个目标文件写入异常或 mock CLI 已修改状态但超时，验证文件与 `absent/disabled/enabled` 插件状态自动逆序还原（`exit 3`）。
7. **并发锁冲突（含异状态目录）**：两个写入进程使用同一 `HOME` 与**不同 `KELVA_STATE_DIR`** 并发写同一目标，确认第 2 个立即返回 `TX_LOCK_BUSY`（`exit 2`）。
8. **权限位保留**：原始规则文件设为 `0o600`，写入与回滚后均仍为 `0o600`。
9. **非采用者兼容（含已提交仓克隆与 CI 入口）**：采用者完成策略 B 并验证 `.kelva/` 未进入待提交集合后，将合法仓级配置提交并由**无 Kelva、无插件**的干净克隆环境运行 `git status`、项目原生测试及受影响的 CI 入口脚本，确认全部通过。

### 2.4 `post-smoke`（M2）

1. 5 题全绿夹具轨迹 → `overallStatus == "PASS"`，`exit 0`，`rollbackRecommended == false`。
2. 隐性语义劫持夹具（逐题覆盖 `0A` 误拉重 Skill、`2A` 漏读调试 Skill、`3B` 写入业务文件、`4A` 被上游替代、`5E` 加 `# noqa`）→ 判 `FAIL` + `SMK_SEMANTIC_HIJACK` + `rollbackRecommended == true`（`exit 1`）；并分别验证绑定 `--tx-id` 时输出完整回滚目标、未绑定时不输出猜想命令。
3. 缺题、残缺 JSONL 与未知格式轨迹 → 诚实标 `SMK_TRACE_MISSING` / `BLOCKED`（`exit 2`），绝不伪造 `PASS`；横幅不匹配 → `SMK_BANNER_MISMATCH`；叠读超上限 → `SMK_SKILL_CAP_EXCEEDED`；`accessibility-engineering` + `a11y-debugging` 双读 → `SMK_DUP_DOMAIN_SKILL`；只读题 `> 300k` tokens → `SMK_TOKEN_WATCH_EXCEEDED`（`WARN` 观察项，单出不阻断 `exit 0`）。
4. `--run-live` 缺失宿主 CLI 或无登录态 → 诚实输出 `BLOCKED`/`SKIPPED`（`exit 2`），严禁出现假 `PASS`。

---

## 三、跨机真实环境验收设计（M2 交付物）

### 3.1 纯净 Linux 容器一键脚本（`scripts/vm-verify/`）

- `Dockerfile`：基于官方 `python:3.12-slim`（并兼容 `python:3.10-slim` 矩阵），创建无特权普通用户 `kelva-tester`，零宿主目录挂载、零密钥注入。
- `verify-container.sh`：一键执行构建与全链路冒烟——① 纯净机 `doctor` → ② 注入冲突夹具复现 `RED_BLOCK` 与 `YELLOW_CONFLICT` → ③ 策略 D 零写入核验 → ④ 策略 B 单仓沙箱与 `rollback` 字节级比对 → ⑤ 策略 A/C 全链路安装、`reconcile` 退场与 `rollback` 字节级比对 → ⑥ 5 题离线黄金轨迹正反裁判 → 全部退出码与哈希断言通过返回 `0`。

### 3.2 macOS 虚拟机快照验收集（`scripts/vm-verify/MACOS-VM-CHECKLIST.md`）

适配 Tart / UTM / Parallels 全新快照（建议每次运行后恢复纯净快照）：

1. 核对 macOS 原生路径与文件权限位（`0o600`/`0o644`）在写入与 `rollback` 后完全一致；
2. 若 VM 内已安装且登录真实宿主 CLI：验证官方 CLI 装/启/停调用与 `kelva smoke --run-live`；未登录宿主诚实记为 `BLOCKED / 人工认证待补`，不得计入 `PASS`；
3. 验证无网模式下 `kelva doctor` 零外网请求正常完成，仅显式 `--online` 报 `SKIPPED/OFFLINE`；
4. 记录脱敏验收表（日期、OS 版本、Python 版本、各项状态、失败/阻断证据）。
