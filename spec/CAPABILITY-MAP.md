# Kelva 能力图（CAPABILITY-MAP · V1）

> 严格对齐 5 列表头契约，供未来 `arch-harness` 与 `spec-guard` 只读兼容消费。

| Module id | Responsibility | Depends on | Milestone | Status |
| :--- | :--- | :--- | :---: | :---: |
| `kit-manifest` | 声明式清单 `kelva.json` 校验、`lite/standard/full` 与单插件选装解析、锁版本/40 位 SHA 供应链门禁、内联受管块动态渲染（`<= 30` 行、未装零提及）与 LF `sha256` 篡改检测 | — | M1 | approved |
| `preflight-doctor` | 只读离线预检（显式 `--online` 才联网）：P1 依赖/外设、P2 三宿主 Schema Fail-Closed、P3 启停/残影/退役、P4 跨插件契约版本、P5 Skill 碰撞与上下文税、P6 否定窗规则对撞、P7 命令 `deny`，输出三级判定与诊断单 | `kit-manifest` | M1 | approved |
| `tx-installer` | 分级拦截（RED 拒装禁 `--force` / YELLOW 4 选 1 默认 D / GREEN 预览 diff）、CLI 优先与原子写盘、单仓沙箱（选项 B 零碰全局）、幂等 `reconcile`、事务快照、失败自动回滚与字节级 `rollback` | `kit-manifest`, `preflight-doctor` | M2 | approved |
| `post-smoke` | 双模式装后 5 题只读黄金探针（`0A`/`2A`/`3B`/`4A`/`5E`）轨迹归一化与 3 条机械裁判，检出隐性语义劫持立即提示绑定事务的一键 `rollback` | `kit-manifest`, `preflight-doctor` | M2 | approved |

Build order: kit-manifest -> preflight-doctor -> tx-installer, post-smoke
