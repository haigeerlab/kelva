# macOS VM 快照验收清单（Tart / UTM / Parallels）

> 在全新无污染的 macOS 虚拟机快照上执行，每次验收后恢复纯净快照；如未登录真实宿主 CLI，对应项诚实标注 `BLOCKED`，严禁伪造 `PASS`。

## 1. 环境信息（脱敏记录）

| 字段 | 填报值 |
| :--- | :--- |
| 验收日期 | `YYYY-MM-DD` |
| macOS 版本 | `<major.minor>` |
| Python 版本 | `<3.10+>` |
| 宿主机 CLI 登录状态 | `agy / claude / codex` |

## 2. 必验清单

- [ ] **离线纯净机预检**：`PYTHONPATH=src python3 -B -m kelva doctor --home <tmp> --json` 返回 `GREEN_OK`（`exit 0`），目标目录 0 字节变化。
- [ ] **权限位保留**：将 `<tmp>/.gemini/GEMINI.md` 设为 `0o600` → `install --profile lite --yes` → `rollback latest` → 复核仍为 `0o600` 且 SHA-256 逐字节一致。
- [ ] **单仓沙箱（策略 B）**：对临时 git 仓执行 `install --strategy B --yes` → 复核 `<tmp>` 0 字节变化、`.kelva/` 未进 `git status --short` → `rollback --repo <repo> latest` 逐字节复原。
- [ ] **无网模式核查**：断开 VM 网络执行 `doctor`（应正常完成零外网请求）与 `doctor --online`（应诚实报 `SKIPPED:offline_or_unreachable`）。
- [ ] **显式在线探针（可选）**：仅当 VM 内已登录真实宿主 CLI 时执行 `smoke --run-live --host <host> --json`；缺 CLI 或登录态时诚实记为 `BLOCKED`（`exit 2`）。

## 3. 验收结果表

| 编号 | 用例 | 状态（`PASS` / `FAIL` / `BLOCKED` / `SKIPPED`） | 脱敏备注 / 证据 |
| :---: | :--- | :---: | :--- |
| 1 | 离线纯净机 `doctor` | `SKIPPED` | 待 macOS VM 实跑 |
| 2 | `0o600` 权限位往返 | `SKIPPED` | 待 macOS VM 实跑 |
| 3 | 策略 B 与 `git info/exclude` | `SKIPPED` | 待 macOS VM 实跑 |
| 4 | 无网 `doctor --online` 降级 | `SKIPPED` | 待 macOS VM 实跑 |
| 5 | `smoke --run-live`（可选） | `SKIPPED` | 依赖宿主登录态 |
