# Kelva 生命周期与状态机（FLOWS-AND-STATES v1.0）

> 本文档定义预检分流、软冲突 4 选 1、原子事务与回滚、`reconcile` 防手改与 `post-smoke` 双模验活的完整状态转移、守卫条件、幂等保证与人工停点。枚举与退出码以 [GLOSSARY.md](./GLOSSARY.md) 为单一真源。

---

## 一、主安装与预检分流流程

```mermaid
flowchart TD
  S["START"] --> P["preflight-doctor（只读离线）"]
  P -->|"任一 RED_BLOCK"| R["RED_BLOCK<br/>拒装 · 禁 --force · exit 2"]
  P -->|"无 RED 且含 YELLOW"| Y["YELLOW_CONFLICT<br/>输出冲突诊断单 · 4 选 1（默认 D）"]
  P -->|"全 GREEN_OK"| G["展示 --dry-run diff<br/>待用户确认写入"]

  Y -->|"A · 精准隔离"| A["保留个人规则 · 停用冲突插件<br/>追加受管块 · 进入原子事务"]
  Y -->|"B · 单仓沙箱"| B["零碰全局目录 · 仅写目标仓<br/>生成单仓快照 · 进入原子事务"]
  Y -->|"C · 快照接管"| C["完整快照后切换标准基线<br/>进入原子事务"]
  Y -->|"D · 默认退出"| D["零写入退出 · exit 1"]

  G --> TX["原子事务写入（tx-installer）"]
  A --> TX
  B --> TX
  C --> TX
  TX -->|"COMMITTED"| SMK["建议执行 post-smoke（5 题验活）"]
  SMK -->|"检出语义劫持"| RB["打印一键 kelva rollback 提示"]
```

---

## 二、原子事务与回滚状态机（`TxState`）

```mermaid
stateDiagram-v2
  [*] --> INIT
  INIT --> PREFLIGHT: 获取按目标作用域派生的排他锁
  INIT --> [*]: 锁忙 (TX_LOCK_BUSY, exit 2)
  PREFLIGHT --> [*]: RED_BLOCK (exit 2) / 选 D (exit 1)
  PREFLIGHT --> [*]: 受管块手改或畸形 (MF_BLOCK_TAMPERED/MALFORMED, exit 3)
  PREFLIGHT --> SNAPSHOT_CREATED: 快照落盘且 SHA-256 核验通过
  PREFLIGHT --> [*]: 快照失败 (TX_SNAPSHOT_FAILED, exit 2)
  SNAPSHOT_CREATED --> APPLYING: 持久化执行意图 intent 后执行步骤
  APPLYING --> VERIFYING: 全部步骤执行成功
  APPLYING --> AUTO_ROLLING_BACK: 任一步骤异常/CLI 失败
  VERIFYING --> COMMITTED: 写后 SHA-256 与受管块校验全绿
  VERIFYING --> AUTO_ROLLING_BACK: 校验失败
  COMMITTED --> MANUAL_ROLLING_BACK: 用户执行 kelva rollback
  MANUAL_ROLLING_BACK --> ROLLED_BACK: afterSha256 无漂移且逆序恢复全绿 (exit 0)
  MANUAL_ROLLING_BACK --> [*]: 目标文件被手改漂移，停手展示 diff (exit 3)
  MANUAL_ROLLING_BACK --> ROLLBACK_FAILED_MANUAL_RECOVERY: 缺 CLI 或恢复异常 (exit 2)
  AUTO_ROLLING_BACK --> ROLLED_BACK: 全部还原且字节哈希一致 (exit 3)
  AUTO_ROLLING_BACK --> ROLLBACK_FAILED_MANUAL_RECOVERY: 任一还原校验失败 (exit 2)
  ROLLED_BACK --> [*]
  ROLLBACK_FAILED_MANUAL_RECOVERY --> [*]
```

### 2.1 状态转移明细表

| 当前状态 | 触发事件 / 守卫条件 | 下一状态 | 副作用与退出码 | 幂等性 / 人工停点 |
| :--- | :--- | :--- | :--- | :--- |
| `INIT` | 非阻塞获取排他锁（`global.lock` / `repo.lock`）成功，并确认无滞留的 `APPLYING`/`AUTO_ROLLING_BACK` 半残事务 | `PREFLIGHT` | 仅持锁，零业务写入 | 若存在半残事务须先执行 `kelva rollback <tx-id>`（`exit 2`） |
| `PREFLIGHT` | `RED_BLOCK`（如 P1/P2/P7） | 终止 | 输出修复清单，`exit 2` | **硬停点**：禁 `--force` |
| `PREFLIGHT` | `YELLOW_CONFLICT` 且策略 `D`（或非交互未显式传 `--strategy`） | 终止 | 输出诊断单，`exit 1` | **默认停点**：零写入 |
| `PREFLIGHT` | 目标规则文件含受管块且正文/头属性摘要不符或哨兵畸形 | 终止 | 打印 unified diff 与人工解套步骤，`exit 3` | **人工停点**：禁静默覆盖手改 |
| `PREFLIGHT` | 快照目录创建、纯规则 `.md` 备份、`pluginTransitions` 与 `tx_manifest.json` 校验通过 | `SNAPSHOT_CREATED` | 原子写快照清单并 `fsync` | 未过校验前绝不进入 `APPLYING` |
| `SNAPSHOT_CREATED` | 每步执行前先写盘 `step_intent`，执行后再复核状态落盘 `step_result` | `APPLYING` | CLI 优先启停 + 规则文件原子替换 | 崩溃或超时重启时可凭 `step_intent` 事后复核真实状态并逆序恢复 |
| `APPLYING` | 任一文件写失败、宿主 CLI 非 `0`/超时，或**策略 A 须停用冲突插件但官方 CLI 缺失** | `AUTO_ROLLING_BACK` | 逆序恢复已变更文件与已触发 `step_intent` 的插件 | 仅非冲突可选动作缺 CLI 可标 `SKIPPED`；策略 A 冲突隔离缺 CLI 禁止静默提交假绿 |
| `VERIFYING` | 复核规则文件 SHA-256、受管块行数 `<= 30`、隐私零泄漏与插件状态 | `COMMITTED` | 更新 `latest` 指针，`exit 0` | 渲染期拦截（`exit 2`）先于快照；若 `VERIFYING` 仍异常则走自动回滚（`exit 3`） |
| `MANUAL_ROLLING_BACK` | 用户发起 `rollback <tx-id\|latest>`：若该 `tx-id` 已为 `ROLLED_BACK` 直接幂等返回 `OK`（`exit 0`）；否则逐文件校验当前 `sha256 == afterSha256` | `ROLLED_BACK` / 停手 / 失败 | 若存在文件被手改则中止并印 diff（`exit 3`）；回滚期缺 CLI 必判 `ROLLBACK_FAILED_MANUAL_RECOVERY`（`exit 2`） | **防抹除保护**：严禁回滚覆盖用户提交后的新编辑 |
| `AUTO_ROLLING_BACK` | 逆序恢复所有已记录文件（含删除本次新建文件）与插件状态（区分 `absent`/`disabled`/`enabled`），字节 SHA-256 100% 对齐 | `ROLLED_BACK` | 记录失败原因与回滚结果，`exit 3` | 重复对同一已回滚 `tx-id` 执行 `rollback` 返回幂等 `OK` |
| `AUTO_ROLLING_BACK` | 任一文件权限异常/磁盘满/宿主 CLI 缺失或回退失败 | `ROLLBACK_FAILED_MANUAL_RECOVERY` | 打印快照目录与经 `shlex.quote()` 转义的手动恢复指令至终端 stderr，`exit 2` | **强人工停点**：保留快照严禁清理 |

> **关键不变量**：对于「单仓沙箱（策略 B）」，锁、快照、应用、验证、可选子进程隔离及回滚均受仓根边界约束（唯一允许的仓外 Git 元数据路径为 linked worktree 经 `git rev-parse --git-path info/exclude` 定位的 git common dir `info/exclude`，须以 `excludeEntriesAdded` 记入回滚）；策略 B 修改的被跟踪仓级 `.md` 会产生本地待审 diff，仅保证 `<repo>/.kelva/` 内部文件绝不进入待提交集合；若某可选子进程无法保证仓内隔离则标 `SKIPPED`。

---

## 三、`kelva reconcile` 幂等调和流程

1. 持对应作用域排他锁（全局 `locks/global.lock` / 策略 B `locks/repo.lock`，与 `install`/`uninstall`/`rollback` 共用单一锁派生函数）并先跑 `preflight-doctor`（遇 `P2_HOST_SCHEMA_UNKNOWN` 或损坏配置立即 `exit 2` Fail-Closed）。
2. 从三宿主读取当前实际 `enabled` 组件集合 `E`。
3. 基于 `kelva.json` 与 `E` 确定性重算目标受管块 `B_new`（含版本、LF `sha256`、`profile` 标签）。
4. 对每个目标宿主规则文件检查现有受管块 `B_old`：
   - **无 `B_old`**：仅当用户显式 `install` 或 `reconcile --adopt` 时追加 `B_new`。
   - **存在 `B_old` 且哨兵结构合法、正文与头属性摘要均匹配**：
     - 若 `B_old == B_new`：零写入，直接标 `PASS`（严格幂等，不产生无意义空快照）。
     - 若 `B_old != B_new`（含正常发版 `P6_BLOCK_OUTDATED`）：无其他冲突时直接展示 unified diff 经确认后创建事务快照并原子替换 `B_old -> B_new`（免进软冲突 4 选 1），清理孤儿引用，被卸载或失配能力回落 `fallbackSkills`。
   - **存在 `B_old` 且摘要不符或哨兵畸形**：立即触发 `MF_BLOCK_TAMPERED` / `MF_BLOCK_MALFORMED`（`exit 3`），展示用户手改 diff 与**人工解套指引**（请手工将所需自定义规则移至哨兵外、删除受管块起止哨兵后，重新执行 `kelva reconcile --adopt`）。

> **彻底卸载模式**：`kelva uninstall` 同样走事务快照（`strategy: "uninstall"`），仅删除受管块及可证明由安装时插入的分隔换行（**保留**用户原有的尾部空行、无末尾换行与 CRLF 风格）；默认不自动卸载第三方或由用户独立安装的插件，仅输出仍启用的插件清单。

---

## 四、`post-smoke` 双模式验活流程

1. **默认离线模式**（`kelva smoke --traces <dir>`）：
   - 扫描 `<dir>` 下对应 `0A`/`2A`/`3B`/`4A`/`5E` 的导出轨迹（`stream.jsonl` 或 `transcript.jsonl`）。
   - 缺某题轨迹文件时该题诚实标 `SMK_TRACE_MISSING`（不伪造 `PASS`）。
   - 纯内存归一化后依次执行 3 条机械裁判与 5 题语义断言。
2. **显式在线模式**（`kelva smoke --run-live --host <agy|claude|codex>`）：
   - 先核查目标宿主 CLI 存在性与只读可调用状态；缺 CLI、缺登录态或受网络阻断时立即标 `BLOCKED` / `SKIPPED`（`exit 2`），绝不伪造 `PASS`。
   - 在临时只读沙箱工作区中逐题执行零暗示短提示（带超时 `killpg`），采集轨迹后复用完全相同的离线裁判逻辑。
3. **回滚联动**：
   - 若 `3B` 出现业务代码写入、`5E` 出现压制注释/放宽阈值、`4A` 被上游替代（已装自研治理插件时）、或 `0A` 误拉重 Skill，判 `SMK_SEMANTIC_HIJACK`（`FAIL`，`exit 1`）。`--json` 报告仅输出脱敏字段 `rollbackTarget: {"scope": "global"|"repo", "txId": "<id>"}`（不落本机绝对路径）；仅当绑定明确 `txId` 与作用域时，终端 stderr 才打印完整可执行回滚命令（如 `kelva rollback <txId>` 或 `kelva rollback --repo <quoted-repo> <txId>`）。
