# Kelva 自治红线（CONSTRAINTS · A 档受保护）

> 本文件为 A 档受保护红线，任何修改或放宽均须人工显式拍板。上限 `<= 40` 行 / `<= 15` 条。

## 1. 运行时与分层硬边界

- **C01 · 纯标准库**：运行时锁定 `Python >= 3.10` 纯标准库，严禁引入任何三方运行依赖。
- **C02 · 核心零 I/O**：`src/kelva/core/` 严禁导入 `adapters`、`cli`、`subprocess`、`os`、`shutil`、`urllib`，严禁 `Path.resolve()` 与任何磁盘/网络读写。
- **C03 · 防逃逸读盘**：`src/kelva/adapters/` 所有文件读写必须经 `Path.resolve()` + `is_relative_to()` 校验边界并拒绝越界 symlink。

## 2. 零侵入与隐私保护

- **C04 · 既有 7 插件只读**：严禁修改 `autopilot-hub`、`arch-harness`、`spec-guard-plugin`、`delegate-plugin`、`kb-plugin`、`agent-relay`、`role-hub` 源码或内部运行态目录。
- **C05 · 隔离测试红线**：开发与自动化测试严禁读写用户真实宿主目录（`~/.gemini/`、`~/.claude/`、`~/.codex/`、`~/.config/delegate/`），统一通过 `--home` 或 `KELVA_HOME_OVERRIDE` 指向临时夹具。
- **C06 · 最小提取与禁落盘秘密**：解析宿主配置时进程内仅提取白名单键、立即丢弃其余字段；严禁读取 `userSettings`/密钥文件/Token/隐私 `kb` 内容，严禁读取非授权环境变量（仅允许定位变量 `KELVA_HOME_OVERRIDE`、`KELVA_STATE_DIR`、`XDG_CONFIG_HOME`、`CODEX_HOME`，隔离模式下须落在授权根内）；快照与日志严禁落盘任何非白名单敏感字段。
- **C07 · 公开仓零隐私**：源码、清单、模板、夹具与文档严禁包含真实本机绝对路径、用户名、私有项目代号或内网域名。

## 3. 安全写盘与供应链底线

- **C08 · 预检强制与 Fail-Closed**：写盘前必先执行只读离线预检；遇损坏 JSON、未知宿主 Schema、无锁外部源、核心命令 `deny` 或事务快照失败立即阻断（`RED_BLOCK`），严禁提供 `--force` 强行覆盖。
- **C09 · CLI 优先不碰私有缓存**：宿主插件装/启/停一律经官方宿主 CLI（支持 `--` 的宿主如 `claude`/`codex` 必带 `--` 分隔符；不支持 `--` 的 `agy` 须先经严格字符白名单与禁 `-` 前缀校验），缺 CLI 时诚实标 `SKIPPED` 并输出手工命令；V1 严禁直接改写宿主 JSON/TOML 配置或手搓复制文件进私有缓存目录。
- **C10 · 受管块预算与防手改**：三宿主内联受管块严格 `<= 30` 行（含哨兵），摘要覆盖规范化正文与头属性（`version`/`profile`）；检测手改或畸形即停手（`exit 3`）并展示 diff，严禁静默覆盖。
- **C11 · 供应链锁版本**：`kelva.json` 所有外部与插件源必须锁定 40 位小写 hex `commit` SHA（`tag` 仅作可读标注），严禁无锁 `main`/`latest` 或 `curl | bash`。
- **C12 · 诚实回执与非采用者兼容**：严禁伪造未执行或受阻项为 `PASS`；业务仓写入的可选配置不得破坏未安装插件同事的原生 `git`/测试/CI 流程，单仓沙箱文件必须经 Git 忽略验证且严禁污染待提交集合。
