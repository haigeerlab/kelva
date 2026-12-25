# AGENTS.md — `kelva` AI 导航地图

> `haigeerlab/kelva`：`Python >= 3.10` 纯标准库，零三方运行依赖。

## 基准文档索引

- 产品与范围：[docs/PRD.md](./docs/PRD.md)
- 唯一术语/枚举/退出码/诊断码字典：[docs/GLOSSARY.md](./docs/GLOSSARY.md)
- 技术架构与信任边界：[docs/ARCHITECTURE.md](./docs/ARCHITECTURE.md)
- 状态机与生命周期：[docs/FLOWS-AND-STATES.md](./docs/FLOWS-AND-STATES.md)
- 数据契约与兼容矩阵：[docs/CONTRACTS.md](./docs/CONTRACTS.md)
- 测试与跨机验收方案：[docs/TEST-PLAN.md](./docs/TEST-PLAN.md)
- 架构决策记录：[docs/decisions/README.md](./docs/decisions/README.md)
- 能力图：[spec/CAPABILITY-MAP.md](./spec/CAPABILITY-MAP.md)
- 自治红线（A 档受保护）：[CONSTRAINTS.md](./CONSTRAINTS.md)
- 安全策略：[SECURITY.md](./SECURITY.md)

## 目录分层与硬边界

- `src/kelva/core/`：L1 纯判定核。禁导入 `adapters`/`cli`/`subprocess`/`os`/`shutil`/`urllib`/`socket`/`sqlite3`/`tempfile`/`glob` 及 `pathlib.{Path,PosixPath,WindowsPath}`；禁 `.resolve()` 与磁盘/网络读写。
- `src/kelva/adapters/`：L2 薄 I/O 适配壳。统一经 `Path.resolve()` + `is_relative_to()` 拒越界 symlink；最小白名单提取配置。
- `src/kelva/cli/`：L3 薄 CLI 入口壳。严格映射退出码 `0/1/2/3`。
- `manifests/`：官方声明式清单（强锁 40 位小写 hex `commit` SHA）。
- `tests/`：`tests/unit/` 纯单测（`core/` 分支覆盖率 `>= 95%`）与 `tests/integration/` 隔离 `HOME` 集成测试。

## 常用检查命令

```bash
ruff check --target-version py310 src tests
python3 -B -m unittest discover -s tests -t . -v
arch-harness doctor --json
arch-harness structure --json
arch-harness check --stage milestone --json
```

## 变更与红线

- 提交信息、PR 标题与正文使用中文并带类型前缀；代码与注释使用英文。
- 严禁写入本机绝对路径、用户名、私有项目代号、内网域名或明文密钥。
- 严禁在开发或测试中读写用户真实宿主目录（统一使用 `--home` 或 `KELVA_HOME_OVERRIDE` 隔离）。
- 严禁修改既有 7 个核心插件仓；修改 `CONSTRAINTS.md` 或放宽 `.harness/manifest.json` 前须人工拍板。
