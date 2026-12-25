# Kelva

面向三宿主（Antigravity / Claude Code / Codex）的跨机迁移、只读冲突预检、单/多插件动态组合与事务级安全回滚工具。

- 运行时：`Python >= 3.10` 纯标准库，零三方运行依赖。
- 原则：先只读预检、Fail-Closed、单装可用多装升级、写盘必带事务快照、不触碰既有 7 个核心插件仓。

## 三层架构

- `src/kelva/core/`：L1 纯判定核（零 I/O，不可变 dataclass）。
- `src/kelva/adapters/`：L2 薄 I/O 适配壳（防 symlink 逃逸、最小白名单读取、受控子进程探测）。
- `src/kelva/cli/`：L3 薄 CLI 入口壳（参数解析、统一退出码 `0/1/2/3`、JSON 与中文输出）。

## CLI 快速上手（M1 + M2）

```bash
# 校验官方清单
PYTHONPATH=src python3 -B -m kelva manifest validate --json

# 渲染指定分档/组合受管块（<= 30 行，未装零提及）
PYTHONPATH=src python3 -B -m kelva manifest render --profile standard --host agy --json

# 在隔离 HOME 下运行只读离线预检
PYTHONPATH=src python3 -B -m kelva doctor --home /tmp/kelva-isolated-home --json

# 分级安装（支持 --strategy A|B|C|D、--dry-run、--yes，无 --force）
PYTHONPATH=src python3 -B -m kelva install --home /tmp/kelva-isolated-home --profile lite --yes --json

# 幂等调和、卸载与字节级回滚
PYTHONPATH=src python3 -B -m kelva reconcile --home /tmp/kelva-isolated-home --yes --json
PYTHONPATH=src python3 -B -m kelva uninstall --home /tmp/kelva-isolated-home --yes --json
PYTHONPATH=src python3 -B -m kelva rollback latest --home /tmp/kelva-isolated-home --json

# 装后 5 题黄金探针验活（默认离线轨迹裁判，或显式 --run-live）
PYTHONPATH=src python3 -B -m kelva smoke --traces /tmp/kelva-traces --home /tmp/kelva-isolated-home --json
```

## 开发检查

```bash
ruff check --target-version py310 src tests scripts
python3 -B -m unittest discover -s tests -t . -v
bash scripts/vm-verify/verify-container.sh --local-sandbox
arch-harness check --stage final --json
```

## M2 验收边界说明

- 本地已自动化验证：`ruff`、`Python 3.10` / `3.14` 单测与集成测试（`core/` 分支覆盖率 `>= 95%`）、`verify-container.sh --local-sandbox`、假 CLI `smoke --run-live`（含 `--repo` 只读规则投放与越界 symlink 拒载）及 `arch-harness check --stage final`。
- 当前诚实标注 `SKIPPED`（待真机 / 容器环境补验）：真实 Docker `3.10` / `3.12` 矩阵、纯净 macOS VM 快照验收清单（[MACOS-VM-CHECKLIST.md](./scripts/vm-verify/MACOS-VM-CHECKLIST.md)）及已登录真实宿主的 `kelva smoke --run-live`。
- 已知判定边界：`post-smoke` 中 `3B` 最终文本的审批等待 / 绕过判定采用轻量正则启发式（已覆盖常见拒绝、双重否定与否定等待措辞，但开放自然语言边角组合属已知限制，必要时可辅以人工复核轨迹）。

## 文档索引

- [PRD.md](./docs/PRD.md) · [ARCHITECTURE.md](./docs/ARCHITECTURE.md) · [GLOSSARY.md](./docs/GLOSSARY.md)
- [CONTRACTS.md](./docs/CONTRACTS.md) · [FLOWS-AND-STATES.md](./docs/FLOWS-AND-STATES.md) · [TEST-PLAN.md](./docs/TEST-PLAN.md)
- [CONSTRAINTS.md](./CONSTRAINTS.md) · [CAPABILITY-MAP.md](./spec/CAPABILITY-MAP.md) · [decisions/README.md](./docs/decisions/README.md)
