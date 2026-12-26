# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).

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
