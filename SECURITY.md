# 安全策略（Security Policy）

## 核心安全边界

1. **Fail-Closed**：遇损坏配置、未知宿主 Schema、无锁外部源、核心命令 `deny` 或越界软链一律阻断（不提供 `--force` 覆盖）。
2. **最小白名单提取**：解析三宿主配置时仅提取白名单键并在进程内立即丢弃其余字段；严禁读取 `userSettings`、API Key、Token、凭据文件或隐私知识库内容。
3. **绝对隔离与零隐私**：所有开发与测试必须通过 `--home` 或 `KELVA_HOME_OVERRIDE` 指向临时目录；报告输出经 `redact.py` 脱敏且禁止落盘本机绝对路径或敏感信息。
4. **供应链锁版本**：`manifests/kelva.json` 强制要求 40 位小写 hex `commit` SHA，`tag` 仅作人类可读标注。

## 漏洞上报

请勿在公开 Issue 中贴出真实密钥、Token 或个人本地路径。请通过仓库维护者私密安全通道报告，并附上最小脱敏复现步骤与预期/实际退出码。
