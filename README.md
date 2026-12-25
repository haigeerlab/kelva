# Kelva

面向三宿主（Antigravity / Claude Code / Codex）的跨机迁移、只读冲突预检、单/多插件动态组合与事务级安全回滚工具。

- 运行时：`Python >= 3.10` 纯标准库，零三方运行依赖。
- 原则：先只读预检、Fail-Closed、单装可用多装升级、写盘必带事务快照、不触碰既有 7 个核心插件仓。

## 三层架构

- `src/kelva/core/`：L1 纯判定核（零 I/O，不可变 dataclass）。
- `src/kelva/adapters/`：L2 薄 I/O 适配壳（防 symlink 逃逸、最小白名单读取、受控子进程探测）。
- `src/kelva/cli/`：L3 薄 CLI 入口壳（参数解析、统一退出码 `0/1/2/3`、JSON 与中文输出）。

## M1 CLI 快速上手（只读基线）

```bash
# 校验官方清单
PYTHONPATH=src python3 -B -m kelva manifest validate --json

# 渲染指定分档/组合受管块（<= 30 行，未装零提及）
PYTHONPATH=src python3 -B -m kelva manifest render --profile standard --host agy --json

# 在隔离 HOME 下运行只读离线预检
PYTHONPATH=src python3 -B -m kelva doctor --home /tmp/kelva-isolated-home --json
```

## 开发检查

```bash
ruff check --target-version py310 src tests
python3 -B -m unittest discover -s tests -t . -v
arch-harness check --stage milestone --json
```

## 文档索引

- [PRD.md](./docs/PRD.md) · [ARCHITECTURE.md](./docs/ARCHITECTURE.md) · [GLOSSARY.md](./docs/GLOSSARY.md)
- [CONTRACTS.md](./docs/CONTRACTS.md) · [FLOWS-AND-STATES.md](./docs/FLOWS-AND-STATES.md) · [TEST-PLAN.md](./docs/TEST-PLAN.md)
- [CONSTRAINTS.md](./CONSTRAINTS.md) · [CAPABILITY-MAP.md](./spec/CAPABILITY-MAP.md) · [decisions/README.md](./docs/decisions/README.md)
