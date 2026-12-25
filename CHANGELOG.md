# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).

## [Unreleased]

### Added
- M0：完成 17 份正式设计与契约文档基线（`CONSTRAINTS.md`、`docs/`、`spec/`）。
- M1：初始化 `haigeerlab/kelva` 仓、`arch-harness` 护栏及只读基线（`kit-manifest` + `preflight-doctor` + L2 适配层 + L3 CLI）。
- M2：实现 `tx-installer`（并发作用域锁、分级分流 4 选 1、策略 B 单仓沙箱与 linked worktree `info/exclude`、CLI 优先、原子写盘、幂等 `reconcile`、字节级 `rollback`）、`post-smoke`（5 题黄金探针 + 3 条机械裁判 + 离线/在线双模）、跨机验收集 `scripts/vm-verify/` 及启用 `security` 门禁。本地已通过 `ruff`、Python 3.10/3.14 测试（`core/` 分支覆盖率 `>= 95%`）、`verify-container.sh --local-sandbox`、假 CLI `smoke --run-live` 只读/单仓投放测试及 `arch-harness check --stage final`；真实 Docker 3.10/3.12 矩阵、纯净 macOS VM 快照清单及已登录真实宿主 `smoke --run-live` 诚实记为 `SKIPPED` 待真机验收。
