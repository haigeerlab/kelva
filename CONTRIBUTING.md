# 贡献指南（Contributing）

## 环境与依赖

- `Python >= 3.10`（纯标准库，零三方运行依赖）。
- 代码检查：`ruff check --target-version py310 src tests`（请保留 `timezone.utc`，勿改为仅 3.11+ 可用的 `datetime.UTC`）。
- 单元测试与集成测试：`python3 -B -m unittest discover -s tests -t . -v`。
- 护栏检查：`arch-harness check --stage milestone --json`。

## 协作规范

- `src/kelva/core/` 保持绝对零 I/O，不得导入 `adapters`/`cli`/`os`/`subprocess`/`shutil`/`urllib` 或调用 `.resolve()`。
- 测试严禁读写用户真实宿主目录，一律使用 `tempfile.TemporaryDirectory()` 与 `--home` 隔离。
- 提交说明与 PR 使用中文并带类型前缀（`feat:`/`fix:`/`docs:`/`test:`/`chore:`）；代码与注释使用英文。
- 严禁提交真实本机路径、用户名、内网域名或明文密钥。
