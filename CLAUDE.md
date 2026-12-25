# CLAUDE.md

请先阅读 [AGENTS.md](./AGENTS.md) 与 A 档受保护红线 [CONSTRAINTS.md](./CONSTRAINTS.md)。

- 运行时锁定 `Python >= 3.10` 纯标准库，`ruff` 必须使用 `--target-version py310`。
- 所有自动化测试必须通过 `--home` 或 `KELVA_HOME_OVERRIDE` 指向临时隔离目录，严禁触碰真实宿主配置。
- 提交说明使用中文并带类型前缀（`feat:`/`fix:`/`docs:`/`test:`/`chore:`）；代码与注释使用英文。
