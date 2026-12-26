# Kelva 架构决策记录索引（ADR）

> 记录难以逆转的核心架构取舍与备选方案；旧 ADR 永不删除，演进时新增 ADR 并标注 `Superseded by ADR-XXX`。

| 编号 | 标题 | 状态 | 日期 |
| :--- | :--- | :---: | :---: |
| [ADR-001](./ADR-001-stdlib-only-and-zero-intrusion.md) | 纯标准库运行时与对既有 7 插件零侵入独立建仓 | `Accepted` | 2026-12-25 |
| [ADR-002](./ADR-002-inline-managed-block-with-sha256.md) | 三宿主统一内联受管块 + LF `sha256` 篡改检测 | `Accepted` | 2026-12-25 |
| [ADR-003](./ADR-003-cli-first-and-host-schema-fail-closed.md) | 官方 CLI 优先插件操作与宿主配置 Schema Fail-Closed | `Accepted` | 2026-12-25 |
| [ADR-004](./ADR-004-dual-mode-post-smoke-probes.md) | 装后 5 题黄金探针采用离线裁判 + 显式在线双模式 | `Accepted` | 2026-12-25 |
| [ADR-005](./ADR-005-immutable-source-cache-and-idempotent-plugin-orchestration.md) | 按 SHA 不可变源码槽位与三宿主幂等插件编排 | `Accepted` | 2026-12-26 |
