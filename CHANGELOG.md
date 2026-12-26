# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).

## 1.2.5 - 2026-12-27

### Changed
- （#27）默认清单将 Role Hub 锁定至 `v0.1.12` 及对应提交，其余七个组件保持不变。仅升级 Kelva 不会重装宿主插件。

## 1.2.4 - 2026-12-27

### Changed
- （#25）更新默认清单中的三个组件版本及锁定提交。Autopilot 升至 `v0.2.4`，KB 升至 `v0.1.7`，Agent Relay 升至 `v0.13.2`。其余五个组件保持不变。仅升级 Kelva 不会重装宿主插件。
- （#24）将 Kelva 仓库的治理工作流统一锁定到 Autopilot `v0.2.4` 对应的提交。

## 1.2.3 - 2026-12-26

### Fixed
- （#22）`kelva status` 和 `kelva list` 按宿主区分包版本与接口版本。包版本无法确认或各宿主版本不一致时，汇总版本保留为未知。
- （#22）`kelva install` 成功后的文本回执列出待手工安装项、跳过的宿主和后续提醒。arch-harness 初始化示例补齐语言参数。

### Changed
- （#22）完整检查统一由 arch-harness 执行，消除重复的 Ruff 和单测调用，保留原有四项门禁。

## 1.2.2 - 2026-12-26

### Changed
- （#20）更新默认清单的三个组件版本及锁定提交。Autopilot 升至 `v0.2.3`，Spec Guard 升至 `v0.111.2`，Role Hub 升至 `v0.1.11`。其余五个组件保持不变。

升级 Kelva 后可用 `kelva upgrade --dry-run` 预览已纳管插件的变更。Role Hub 仍需按提示手工安装。

## 1.2.1 - 2026-12-26

### Fixed
- （#18）校准默认清单中的 6 个标签和 5 个提交。锁定 arch-harness `v0.4.2`、Spec Guard `v0.111.1`、KB `v0.1.6`、Agent Relay `v0.13.1` 和 Role Hub `v0.1.10`。Agent Skills 仅修正标签为 `0.6.21`，Autopilot 和 Delegate 保持原锁定值。
- （#14）`kelva upgrade` 预览分开展示已纳管升级和通过 `--adopt` 待纳管的升级。

### Changed
- （#15）同一命令内复用 CLI 探测结果，减少重复调用。
- （#16、#17）对齐宿主命令参数约束与容器验证文档，更新治理工作流引用。
- （#18）新增维护者发版前只读检查 `python3 -B scripts/check_component_pins.py`，核对标签与锁定提交，并提示与最新正式发布的差异。

升级 Kelva 后可用 `kelva upgrade --dry-run` 预览存量变更。arch-harness 和 Role Hub 仍需按提示手工安装。

## 1.2.0 - 2026-12-26

次版本发布，新增 `kelva setup` 交互勾选向导与 `kelva upgrade` 锁 SHA 批量升级闭环，并修正 4A 探针调用证据判定与测试占位符。

### Added
- （#11）新增 `kelva setup` 交互勾选向导（纯标准库 `termios`/`tty` + ANSI 交互、非 TTY/CI 自动降级 `--plain` 编号菜单、`--json` 零帧只读预览），支持按档位/单组件声明式增删勾选与依赖闭环展开、单锁内预检/台账/宿主 4 字段配置签名 TOCTOU 复核及局部失败后受管块纠偏。
- （#11）新增 `kelva upgrade` 锁 40 位 Commit SHA 批量升级（严格对齐 `manifests/kelva.json`，不拉 `main`/`latest`），支持 `--adopt` 显式接管非托管安装、保留 `disabled` 插件状态、对非 Kelva 托管的 Claude/Codex marketplace 前置返回 `manual_migration_required` 并保留执行回执中的迁移清单，升级后自动对齐受管规则块；Python CLI 组件（`arch-harness`/`role-hub`）继续保持零写入仅输出锁 SHA 安装命令。
- （#11）更新 `docs/CONTRACTS.md` 与 `README.md` 补齐 `kelva.setup_plan/v1`、`kelva.upgrade_plan/v1` 契约及使用文档。

### Fixed
- （#10）修正 `post-smoke` 4A 治理与审查探针判定逻辑，改按实际调用证据判定，排除紧邻管道、分号或重定向前的帮助/演练命令误判（同步更新 `spec/post-smoke.md` 与 `scripts/vm-verify/verify-container.sh`）。
- （#12）将 `tests/unit/test_upgrade.py` 中的测试占位路径前缀替换为 `<home>/.kelva/`，消除 `autopilot/rule/local-paths` 规则误报。

### Verification Notes
- 本地与 CI 已验证：`ruff`、Python `3.10` 全量单测与集成测试（`119/119`）、Python `3.12` CI 矩阵及 `src/kelva/core/` 分支覆盖率 `>= 95%`、Python `3.14` V1.2 集成测试、`scripts/check_security.py`、`verify-container.sh --local-sandbox`、`hygiene_budget.py`、`local_paths.py` 及多轮 Codex 异厂商只读终检（`0 blocking`）。
- 诚实标注为 `SKIPPED`：V1.2 真实 Docker 断网容器矩阵、纯净 macOS VM 快照清单、已登录真实宿主的 `kelva smoke --run-live` 以及真实宿主的 Claude/Codex marketplace 删除操作。

## 1.1.1 - 2026-12-26

补丁版本，修复无 `--version` 及 `pip install --user` Python CLI 探测误报，并统一无权限与符号链接环的 Fail-Closed 错误契约。

### Fixed
- （#8）修复 `adapters/runtime_probe.py` 仅探测 `--version` 且对所有 CLI 覆写 `HOME` 导致 `arch-harness` / `role-hub` 误报未安装的问题：默认保持临时 `HOME` + `XDG_*` 隔离（保护 `gh`/`git`/`ruff`/`node`/`claude`/`codex` 零写入），仅对 user-site Python CLI 白名单保留真实 `HOME`，并在 `--version` 非 0（且非超时/`OSError`）时回退探测 `--help`。
- （#8）修复 `adapters/fs_safe.py` 与 `adapters/host_probe.py` 在无权限路径上抛出未捕获 `PermissionError` 堆栈（以及 Python 3.14 中 `Path.exists()`/`is_symlink()` 将权限拒绝吞为 `False`）的缺陷：统一通过 `_safe_stat`（`os.stat`/`os.lstat`）将 `PermissionError` 转为 `FS_PERMISSION_DENIED`（`exit 2`，仅带路径基名）并将 `ELOOP` 符号链接环转为 `FS_SYMLINK_ESCAPE`（`exit 2`）。

## 1.1.0 - 2026-12-26

次版本发布，升级为三宿主（Antigravity / Claude Code / Codex）声明式插件编排管理器核心闭环，并修复 Codex CLI 适配缺陷与 `gh --version` 写状态污染。

### Added
- （#6）新增 [ADR-005](./docs/decisions/ADR-005-immutable-source-cache-and-idempotent-plugin-orchestration.md)，扩展 `docs/CONTRACTS.md`、`docs/GLOSSARY.md`、`README.md` 及 `manifests/kelva.json` 可选字段 `summary`、`recommendedFor`、`install`（保持 `schemaVersion: 1` 与 8 个真实 40 位 Commit SHA）。
- （#6）新增 `kelva status`（别名 `list`）、`kelva add`、`kelva remove` 子命令及 L1 纯核模块 `core/{manage_models,manifest_install,manager,manager_render}.py`（单文件均 `<= 500` 行；`cli/main.py` 瘦身至 398 行）。
- （#6）新增 L2 按 SHA 不可变源码槽位缓存 `adapters/source_cache.py`（Git 环境净化、`.git/config` 节/键白名单拦截 `[include]`/`hooks`/`fsmonitor`/`filters`、`--ignored=matching --untracked-files=all` 脏树校验、全树 symlink 防逃逸、隔离模式禁网并支持 `--source-root`）。
- （#6）新增 L2 所有权台账 `adapters/ownership_store.py`（`0o600` 原子写入、写前严格校验拒绝覆盖损坏原件、台账写失败保留已完成宿主操作记录）。
- （#6）`kelva install` 升级支持 `--hosts`、`--source-root`、`--rules-only`，保持外层 `kelva.tx_plan/v1` 与 `kelva.tx_manifest/v1` 契约兼容并在编排后重探取「所选 ∩ 实际启用」交集写入受管块。
- （#6）Python CLI 组件（`arch-harness` / `role-hub`）死守写入边界，仅探测状态并输出锁 40 位 SHA 的 `pip install` 命令（`runtime_probe.py` 新增 `role-hub` 探测）。

### Fixed
- （#6）修复 V1 `host_cli.py` 对 Codex 盲发 `disable` 的缺陷（Codex 仅映射 `add`/`remove`，遇 `enable`/`disable` 返回 `SKIPPED` 并提示 `codex plugin remove`）；实测 `claude`/`codex` 带 `--`、`agy` 拒 `--` 改白名单校验；隔离模式清除 `CLAUDE_CONFIG_DIR` 等覆写变量；复用同名 marketplace 前核验来源路径严格匹配锁定槽位。
- （#6）修复 `runtime_probe.py` 中 `gh --version` 在 Linux Runner 向 `$HOME/.local/state/gh/device-id` 写入状态文件破坏只读 0 字节保证的问题（改用独立空临时目录隔离探测环境）。

### Verification Notes
- 本地已验证：`ruff`、Python `3.10`（88/88）/ `3.14`（53/53）、`core/` 分支覆盖率 `>= 95%`、`arch-harness check --stage final`、`check_security.py`、`verify-container.sh --local-sandbox`、`hygiene_budget.py`、`local_paths.py`、`no_secrets.py`。
- 真实 Docker 断网容器矩阵（`--network none`、非 root `kelva-tester`）已验证：`Python 3.10` & `3.12` 6 步 E2E 全绿、`py3.10` 全量 88/88 测试通过，非 editable wheel 安装后于 `/tmp` 不传 `--manifest` 实跑 `kelva manifest validate`、`kelva status`、`kelva doctor` 全部 `exit 0`。
- 仍诚实标注 `SKIPPED`：纯净 macOS VM 快照清单与已登录真实宿主的 `kelva smoke --run-live`。

## 1.0.1 - 2026-12-26

补丁版本，修复非 root 验证镜像离线构建权限与非 editable wheel 安装后的默认清单解析缺陷。

### Fixed
- （#3）修复 `scripts/vm-verify/Dockerfile` 中 `/workspace/kelva` 由 `root` 自动创建导致非 root 用户 `kelva-tester` 离线构建 wheel 报 `Permission denied` 的问题，并在 `README.md` 同步已通过的 Docker `3.10` / `3.12` 断网容器矩阵验收状态。
- （#4）新增 `manifests/__init__.py` 与 L2 `src/kelva/adapters/manifest_store.py`，在 `pyproject.toml` 中通过 `kelva._bundled_manifests` 将仓库唯一真源 `manifests/kelva.json` 打包进 wheel，修复非 editable wheel 安装后在源码树外省略 `--manifest` 时报 `MF_SCHEMA_INVALID` 的问题（`src/kelva/cli/main.py` 同步精简净减 `24` 行）。

## 1.0.0 - 2026-12-26

首版 V1 正式发布基线，完成三宿主（Antigravity / Claude Code / Codex）只读预检、动态组合、事务安装回滚、装后 5 题黄金探针验活及 GitHub Actions CI / `autopilot` 治理闭环。

### Added
- **M0 文档与契约基线**：完成 17 份正式设计与契约文档（`CONSTRAINTS.md`、`docs/`、`spec/`）及 L0 仓库门面（`README.md`、`AGENTS.md`、`CLAUDE.md`、`SECURITY.md`、`CONTRIBUTING.md`、`LICENSE`）。
- **M1 只读基线闭环**：
  - `kit-manifest`：L1 纯判定核（零 I/O）、官方清单 `manifests/kelva.json`（锁定 8 个核心组件的真实 40 位 Commit SHA）及受管块渲染（`<= 30` 行、未装零提及）。
  - `preflight-doctor`：三宿主配置解析与 Python 3.10 严格 TOML 回退解析器、P1–P7 探针、脱敏与只读预检 CLI（`manifest validate|render`、`doctor`）。
- **M2 事务安装回滚与装后验活闭环**：
  - `tx-installer`：并发作用域锁、分级分流 4 选 1（`--strategy A|B|C|D`）、策略 B 单仓沙箱与 linked worktree `info/exclude`、CLI 优先、原始字节级原子写盘、幂等 `reconcile`、卸载 `uninstall` 及字节级 `rollback`（含未完成事务漂移保护 `TX_ROLLBACK_DRIFTED`）。
  - `post-smoke`：5 题黄金探针 + 3 条机械裁判 + 离线轨迹 / 显式 `--run-live` 双模（含 `--repo` `0o444` 只读规则投放与 symlink 拒载；未支持只读模式的宿主 fail-closed 返回 `BLOCKED`）。
  - 工程护栏与跨机验收集：启用 `scripts/check_security.py` 安全门禁，补充 `scripts/vm-verify/`（`Dockerfile`、`verify-container.sh`、`MACOS-VM-CHECKLIST.md`）。
- **CI 与治理工作流**：接入 `.github/workflows/ci.yml`（Python `3.10` / `3.12` 矩阵、`coverage >= 95%`、`ruff`、`check_security.py`、`verify-container.sh --local-sandbox`、`CI required` 聚合门禁）及固定 40 位 Hub SHA 的 `t4-guard.yml` 与 `autopilot-rules.yml`。

### Fixed
- 在 `tests/integration/test_tx_installer_cli.py` 的 stale plan 测试中向 `resolve_roots` 显式传入 `env={}`，修复 GitHub Actions `ubuntu-24.04` runner 默认导出 `XDG_CONFIG_HOME` 导致的隔离越界误报。
- （#1）`P3_HOST_ASYMMETRY` 仅检查官方清单中声明 `>= 2` 宿主的跨宿主组件（排除退役插件），消除单宿主/内置插件的对称噪声。
- （#1）`P6_RULE_CONTRADICTION`（`t4_auto_merge`）改为 ASCII 词边界匹配并仅在无放行语义动词时剔除 `T4 门禁` 与 `auto-merge`/`自动合并` 的并列提及，消除三宿主规则文件中的误报。

### Verification Notes
- 本地已验证：`ruff`、Python `3.10` / `3.14` 测试套件、`src/kelva/core/` 分支覆盖率 `>= 95%`、`verify-container.sh --local-sandbox`、假 CLI `smoke --run-live`、`scripts/check_security.py` 及 `arch-harness check --stage final`。
- GitHub Actions（#1）已验证：`CI`（Python `3.10` / `3.12` 矩阵、`coverage >= 95%`、`manifest validate`、`verify-container.sh --local-sandbox`、`ruff`、`scripts/check_security.py`、`kelva --help`、`CI required`）、`t4-guard` 及 `autopilot-rules`（含 9 条子规则）。
- 诚实标注为 `SKIPPED`（待真机 / 容器环境按需补验）：真实 Docker `3.10` / `3.12` 容器矩阵、纯净 macOS VM 快照清单（`scripts/vm-verify/MACOS-VM-CHECKLIST.md`）及已登录真实宿主的 `kelva smoke --run-live`。
- 已知判定边界：`post-smoke` 中 `3B` 最终文本的审批等待 / 绕过判定采用轻量正则启发式，开放自然语言边角组合属已知限制，必要时辅以人工复核轨迹。
