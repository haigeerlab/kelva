# ADR-003：官方 CLI 优先插件操作与宿主配置 Schema Fail-Closed

- **Status**: `Accepted`
- **Date**: 2026-12-25

## Context

三宿主的内部插件缓存与配置文件结构由各自厂商控制，随时可能随版本升级而变更。直接拷贝文件至宿主私有缓存或盲写未知 JSON/TOML 结构存在严重的数据损毁风险。

## Decision

1. 插件装/启/停优先调用各宿主官方 CLI（固定参数数组 `shell=False` + 超时 `killpg`）；本机缺失对应 CLI 时诚实标 `SKIPPED` 并输出等价手工命令，严禁手搓复制文件进宿主私有缓存目录。
2. V1 严禁直接改写宿主 JSON/TOML 配置文件；Kelva 自身允许写入面严格限定为：① 纯规则 `.md` 文件内联受管块（`tmp + fsync + copymode + os.replace + parent dir fsync`，目标软链 Fail-Closed 拒写）；② Kelva 自身状态/锁/快照目录（全局 `~/.kelva/` 或策略 B `<repo>/.kelva/`）；③ 策略 B 可选追加且记入回滚的 Git `info/exclude`（含 linked worktree 的 git common dir）。
3. 一旦配置文件出现语法损坏或未注册的新结构，立即 Fail-Closed 报 `RED_BLOCK`（`P2_CONFIG_CORRUPTED` / `P2_HOST_SCHEMA_UNKNOWN`），阻断写入且禁 `--force`。

## Alternatives Considered

- **直接解析并改写宿主私有缓存目录**：极易随宿主版本升级损坏状态或触发宿主安全校验失败。
- **宽松合并写入未知 JSON**：可能无声吞掉宿主新字段导致整个宿主启动异常。

## Consequences

- 正面：彻底消除写坏宿主配置的风险，边界清晰、可审计、可字节级回滚。
- 负面：宿主发布新配置结构时需及时更新 `host_schema.py` 白名单；无 CLI 环境需用户按提示执行手工命令。
