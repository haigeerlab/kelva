# Module Spec: `tx-installer`（M2）

> 对齐 [CAPABILITY-MAP.md](./CAPABILITY-MAP.md)、[FLOWS-AND-STATES.md](../docs/FLOWS-AND-STATES.md) 与 [CONTRACTS.md](../docs/CONTRACTS.md)。

## 1. Objective

在 `preflight-doctor` 强护栏下执行分级安装、软冲突 4 选 1 安全分流、单仓沙箱试用、CLI 优先插件操作、动态受管块幂等 `reconcile` 与完整事务快照字节级 `rollback`。

## 2. Functional Requirements

1. **并发排他锁**：所有写操作（`install` / `reconcile` / `uninstall` / `rollback`）启动时非阻塞申请统一单锁（全局模式 `<resolved-home>/.kelva/locks/global.lock`，策略 B `<repo>/.kelva/locks/repo.lock`，与 `KELVA_STATE_DIR` 解耦），并确认无滞留的 `APPLYING`/`AUTO_ROLLING_BACK` 半残事务；锁忙返回 `TX_LOCK_BUSY`（`exit 2`）。
2. **分级强制分流**：
   - `RED_BLOCK`：直接拒装（`exit 2`；受管块手改/畸形返 `exit 3`），不提供 `--force` 参数。
   - `YELLOW_CONFLICT`：展示《冲突诊断单》，交互选择 `A/B/C/D`（默认 `D`）；非交互未显式传 `--strategy` 时等同 `D`（`exit 1`，零写入）。
   - `GREEN_OK`（或仅含 `P6_BLOCK_OUTDATED`）：支持 `--dry-run` 输出 unified diff；非交互可用 `--yes` 确认写入（`--yes` 绝不绕过 `RED_BLOCK` / `MF_BLOCK_TAMPERED` / 未传策略的 `YELLOW_CONFLICT`）。
3. **策略 B（单仓沙箱）硬隔离**：锁、快照、应用、验证、可选子进程隔离及回滚均受 `<repo>` 边界约束（唯一允许的仓外 Git 元数据为 linked worktree 经 `git rev-parse --git-path info/exclude` 定位的 `info/exclude`，以 `excludeEntriesAdded` 记入回滚）；不改 `.gitignore`，仅保证 `<repo>/.kelva/` 不进入待提交集合；若可选 `arch-harness` lite 无法保证仓内隔离则标 `SKIPPED`。
4. **CLI 优先与规则文件原子写盘**：宿主插件装/启/停一律经 `host_cli.py`（`shell=False`、显式 `--` 分隔符、超时 `killpg`）调用官方 CLI，V1 严禁直接改写宿主 JSON/TOML 或手搓写私有缓存目录；缺 CLI 时诚实标 `SKIPPED` 并输出手工命令。纯规则 `.md` 修改遵循 `tmp + fsync + copymode + os.replace + parent dir fsync`（目标本身为软链时 Fail-Closed 拒写）。
5. **幂等 `reconcile` 与手改解套**：根据当前实际 `effective_state`（区分启用兼容 vs 失配降级）重算受管块；若未变则零写入不造空快照；若检测到手改或畸形（`MF_BLOCK_TAMPERED` / `MF_BLOCK_MALFORMED`），立刻中止（`exit 3`）并输出 diff 与人工解套步骤。
6. **完整事务快照与字节级 `rollback`**：写入前原子生成 `kelva.tx_manifest/v1`（仅备份纯规则 `.md` 原文，宿主配置仅记 `pluginTransitions` 逆操作并区分 `absent/disabled/enabled`）；每步先落盘 `step_intent` 再执行；`APPLYING`/`VERIFYING` 任一步异常即自动逆序回滚（`exit 3`）；手工 `kelva rollback <tx-id|latest> [--repo <path>]` 必先验证 `afterSha256` 无漂移（防覆盖用户新编辑，漂移停手 `exit 3`），且回滚期缺 CLI 必判 `ROLLBACK_FAILED_MANUAL_RECOVERY`（`exit 2`，保留快照并打印经 `shlex.quote()` 转义的恢复步骤至 stderr）。

## 3. CLI & Exit Codes

- `kelva install [--home <dir>] [--repo <path>] [--profile <p> | --plugins <ids>] [--strategy A|B|C|D] [--dry-run] [--yes] [--json]`
- `kelva reconcile [--home <dir>] [--repo <path>] [--adopt] [--dry-run] [--json]`
- `kelva uninstall [--home <dir>] [--repo <path>] [--dry-run] [--json]`
- `kelva rollback [<tx-id>|latest] [--home <dir>] [--repo <path>] [--json]`
- 退出码：`0` 成功；`1` 策略 D 默认退出；`2` `RED_BLOCK` / 锁忙 / 快照失败 / 回滚失败；`3` 故障已自动回滚 / 受管块被手改中止。
