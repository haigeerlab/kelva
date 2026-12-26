# ADR-005：按 SHA 不可变源码槽位与三宿主幂等插件编排

- **Status**: `Accepted`
- **Date**: 2026-12-26

## Context

V1（`v1.0.1`）已闭环声明式清单、离线只读预检、内联受管块原子快照回滚与 5 题装后验活，但 `kelva install` 仅注入规则受管块并停用冲突插件，用户仍需手工在三宿主（Antigravity / Claude Code / Codex）分别安装或卸载 8 个生态组件，容易遗漏命令差异与版本对齐。同时实测三宿主官方 CLI 存在显著语法差异：

1. `agy`：支持 `plugin install <local_dir>`、`uninstall`、`enable`、`disable`（无 `marketplace` 子命令，且不接受 `--` 参数分隔符，会把 `--` 当成插件名）。
2. `claude`：支持 `plugin marketplace add <src>`、`install <name>@<mkt>`、`uninstall`、`enable`、`disable`（支持 `--` 分隔符）。
3. `codex`：支持 `plugin marketplace add <src>`、`add <name>@<mkt>`、`remove <name>@<mkt>`（无 `enable`/`disable`；支持 `--` 分隔符）。V1 `host_cli.py` 对 Codex 盲发 `disable` 属隐藏缺陷。

## Decision

1. **三宿主真实官方 CLI 映射与能力诚实**：
   - `host_cli.py` 按宿主真实子命令分发：`agy` 传本地目录 `install`/`uninstall`/`enable`/`disable`（严格白名单校验拒前导 `-`）；`claude` 走 `marketplace add` + `install`/`uninstall`/`enable`/`disable`（带 `--`）；`codex` 走 `marketplace add` + `add`/`remove`（带 `--`），遇 `enable`/`disable` 立即返回 `SKIPPED` (`unsupported_disable_on_codex`) 并输出 `codex plugin remove` 手工确认指令，绝不伪造不支持的动作。
2. **按 SHA 不可变本地源码槽位（死守 C03 / C11）**：
   - 为同时满足 40 位小写 hex `commit` SHA 锁版本与 `agy` 仅支持本地目录安装，统一将组件源码缓存至 `<home>/.kelva/sources/<id>/<sha>/`（目录 `0o700`、临时目录验完原子 `os.rename`）。
   - 每次 `git` 调用强制附加防 RCE 参数（`core.hooksPath=/dev/null`、`filter.lfs.smudge=`、`filter.lfs.process=`、`submodule.recurse=false`；远端强制 `protocol.file.allow=never`，仅显式 `--source-root` 本地仓校验边界后放行本地协议）。
   - 落盘与复用前均执行三重校验：`HEAD == sha`、`git status --porcelain` 为空、全树无越界 symlink 且目标 `subdir` 存在且不逃逸。隔离模式（`--home` / `KELVA_HOME_OVERRIDE`）禁止外网拉取，须显式传 `--source-root`。
3. **Python CLI 组件死守写入边界（C05 / C06）**：
   - `arch-harness` 与 `role-hub` 不自动调用 `uv tool` / `pipx` 写入 `~/.local/bin`；`kelva status` / `add` / `install` 仅探测状态并输出锁 40 位 SHA 的官方 `pip install` 命令。
4. **两层一致性边界（拒绝假原子回滚）**：
   - 纯规则 `.md` 受管块继续保持 100% 字节级快照与真原子 `rollback`；
   - 外部黑盒宿主 CLI 插件编排改为**可重入幂等 + 所有权台账**（`<home>/.kelva/ownership.json`，`0o600` 原子写入，仅记录 `createdByKelva` 布尔标识）。中途失败立即停在实况并输出精确手工恢复/重跑命令，绝不盲删用户可能共享的既有 marketplace。插件本体变更完成后重新探测并原子 `reconcile` 受管规则块。

## Alternatives Considered

- **用 `uv tool` / `pipx` 自动安装 Python CLI**：会突破 ADR-003 写入面并污染全局 `~/.local/bin`，且 `role-hub` 会引入未锁哈希传递依赖。
- **使用可变镜像 `~/.kelva/sources/<id>/`**：切换 SHA 易导致宿主缓存与源码路径失步，形成幽灵版本。
- **把外部宿主 CLI 塞进 `tx_manifest` 假原子逆序回滚**：超时或半途失败后无法确知真实落盘态，逆序删除易误伤用户原有 marketplace。

## Consequences

- 正面：`kelva status` / `add` / `remove` / `install` 构成完整声明式编排闭环，修复 Codex CLI 缺陷，三宿主严格锁定 40 位 commit 且保持零侵入、零三方依赖与真原子规则回滚。
- 负面：按 SHA 不可变镜像会占用更多本地磁盘；`arch-harness` / `role-hub` 需用户按输出的锁 SHA 命令手工安装一次；交互勾选向导 `setup` 与批量 `upgrade` 留至 V1.2。
