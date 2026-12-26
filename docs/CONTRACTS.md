# Kelva 机器可读契约与 Schema（CONTRACTS v1.0）

> 本文档锁定 Kelva V1 全部对外与模块间数据结构、受管块格式、三宿主配置白名单及跨插件兼容矩阵。示例均使用脱敏占位符（`<HOME>`、`<SHA40>`），严禁出现真实本机路径或密钥。

---

## 一、`kelva.json` 清单契约（`schemaVersion: 1`）

```json
{
  "schemaVersion": 1,
  "kitVersion": "1.0.0",
  "profiles": {
    "lite": ["arch-harness", "agent-skills"],
    "standard": ["arch-harness", "agent-skills", "autopilot", "delegate"],
    "full": [
      "arch-harness", "agent-skills", "autopilot", "delegate",
      "spec-guard", "kb", "agent-relay", "role-hub"
    ]
  },
  "retiredBlacklist": [
    "module-crew",
    "session-protocol",
    "decision-inbox",
    "tier-guard",
    "delivery-brief",
    "agent-skills-lite"
  ],
  "components": [
    {
      "id": "delegate",
      "kind": "plugin",
      "hosts": ["agy", "claude", "codex"],
      "dependsOn": [],
      "source": {
        "repo": "haigeerlab/delegate-plugin",
        "tag": "v0.24.1",
        "commit": "d6110ba000000000000000000000000000000000"
      },
      "contract": {
        "type": "interface_json",
        "major": 1,
        "minMinor": 15
      },
      "capabilities": ["cross_vendor_review", "scoped_delegation"],
      "fallbackSkills": ["code-review-and-quality"],
      "fallbackAgents": ["code-reviewer"],
      "optional": false
    }
  ]
}
```

### 1.1 硬校验规则

- `schemaVersion` 必须为整数 `1`；未知顶层字段或未知 `components[].kind`（仅允许 `plugin` / `cli` / `upstream`）抛 `MF_SCHEMA_INVALID`。
- 向后兼容可选字段：`components[].summary`、`components[].recommendedFor`、`components[].install`（白名单键：`driver`、`marketplaceName`、`pluginName`、`agySubdir`、`claudeSubdir`、`codexSubdir`、`packageName`、`entryBin`、`postInstallNotes`；`subdir` 须为相对路径且禁 `..`/反斜杠；名称标识符禁前导 `-`）。
- **供应链锁版本（`MF_UNPINNED_SOURCE`）**：`source` 必须包含 40 位小写十六进制 `commit`（匹配 `^[0-9a-f]{40}$`）；`tag`（匹配 `^v?\d+\.\d+\.\d+(-[0-9A-Za-z.-]+)?$`）仅作人类可读标注，不可替代 `commit`；凡出现 `main`、`master`、`HEAD`、`latest` 或 `curl`/`wget` 脚本 URL 一律拒绝。
- **无环依赖（`MF_DEPENDENCY_CYCLE`）**：`components[].dependsOn` 必须引用已声明组件且拓扑无环。
- 示例中的 `commit` 字段在正式 `manifests/kelva.json` 中必须填入经核验的真实 40 位 SHA（不得保留占位零串）。

---

## 二、内联受管块契约（Managed Block v1）

### 2.1 哨兵格式与摘要算法

```markdown
<!-- kelva:managed:begin version=1.0.0 sha256=a1b2c3d4e5f60718 profile=custom:delegate -->
...（仅含已启用组件仲裁条目与未启用组件的上游回落规则）...
<!-- kelva:managed:end -->
```

- **摘要计算（防误改校验）**：以 `version=<v>\nprofile=<p>\n---\n<body>`（`<body>` 为起止哨兵之间按 LF 归一化的正文行，去掉 `\r`）计算 `hashlib.sha256(...).hexdigest()[:16]`；若正文或哨兵头属性 `version`/`profile` 任意一处被手改均触发 `MF_BLOCK_TAMPERED`（注：16 位 hex 摘要定位为防误改指纹，不作密码学抗碰撞承诺）。
- **行上限与 `full` 档预算**：包含 `begin` 与 `end` 两行哨兵在内，总行数严格 `<= 30`（正文最多 28 行，超限抛 `MF_BLOCK_OVER_BUDGET`）。默认模板设计保证即使在 `full` 档（全部 8 个组件启用）下仍不超过 22 行，预留至少 6 行余量给未来回落规则：
  - 第 1–2 行：总仲裁与单装/多装原则 + 8 条硬门禁压缩锚点；
  - 每个已启用组件最多占 `1` 行（8 组件最多 `8` 行）；
  - 未启用组件回落汇总压缩至最多 `4` 行（按域合并列出）；
  - 专家子代理调度、防叠读与横幅准确度压缩至 `4` 行。
- **防重复/畸形哨兵**：若同一文件检测到 `> 1` 组哨兵、或存在未闭合的 `begin`/`end`，按畸形状态拒写并报 `MF_BLOCK_MALFORMED`（`exit 3`）。
- **未装零提及不变量**：`effective_state.active_ids` **严格仅含已启用且契约兼容的组件**（契约失配的 `degraded_ids` 不在 `active_ids` 中，升级提示仅输出至 `doctor` 报告，不写入受管块）；正文渲染严禁出现任何不在 `active_ids` 中的自研组件标识（枚举集合：`autopilot`、`autopilot-hub`、`arch-harness`、`spec-guard`、`delegate`、`kb`、`agent-relay`、`role-hub`）。

---

## 三、三宿主配置 Schema 白名单（Fail-Closed）

> 以下白名单用于 `core/host_schema.py`；仅校验与读取下列字段，**任何其他字段（尤其 `userSettings`、认证字段）严禁读取**；一旦已声明路径出现非预期结构/类型，立刻判 `P2_HOST_SCHEMA_UNKNOWN`（`RED_BLOCK`）。

| 宿主 | 配置文件相对 `<home>` / 授权根路径 | 顶层必须类型 | 已登记允许提取键及严格值类型 | 忽略/拒绝规则 |
| :--- | :--- | :--- | :--- | :--- |
| `agy` | `.gemini/config/config.json` | JSON Object | `plugins`: `dict[str, dict]`；项内 `enabled?: bool`（缺省按未知态告警）、`version?: str`、`source?: str` | 忽略未登记无关顶层键；`plugins` 非 dict、项非 dict、或**任意已声明键出现时类型不符** → `P2_HOST_SCHEMA_UNKNOWN` |
| `claude` | `.claude/settings.json` | JSON Object | `enabledPlugins`: `dict[str, bool \| dict]`（若为 dict 则 `enabled?: bool`）；`permissions.deny`: `list[str]` | 忽略未登记无关顶层键；任一已登记字段类型非法 → `P2_HOST_SCHEMA_UNKNOWN`；JSONC 注释/尾逗号按 `P2_CONFIG_CORRUPTED` 处理 |
| `codex` | `<codex_home>/config.toml`（默认 `.codex/config.toml`） | TOML Table | 顶层可选 `approval_policy?: str`、`sandbox_mode?: str`；`[plugins.*]` 表内 `enabled?: bool`、`version?: str`、`source?: str` | 忽略无关表段；`[plugins.*]` 或已登记标量出现非表/非法类型 → `P2_HOST_SCHEMA_UNKNOWN` |
| `delegate` | `<xdg_config_home>/delegate/config.json` | JSON Object | `review_backend?: str`；`review_backend_by_host?: dict[str, str]` | 忽略无关顶层键；两字段出现时类型非法 → `P2_HOST_SCHEMA_UNKNOWN` |

> **配置文件缺失与诊断分工**：新机上上述配置文件**不存在**属于合法纯净态（`GREEN_OK`）；文件存在但语法损坏报 `P2_CONFIG_CORRUPTED`；已解析但结构/字段类型不符白名单报 `P2_HOST_SCHEMA_UNKNOWN`。二者均属 `RED_BLOCK`（`exit 2`）。
> **Python 3.10 TOML 兼容策略**：`Python >= 3.11` 使用内置 `tomllib`；在 `Python 3.10` 上，解析器须兼容真实 Codex `config.toml` 常见的引号表头（`[plugins."foo@bar"]`）、点号分隔键、内联表，并跳过无关表段的多行数组与多行字符串（对齐既有生态 `autopilot-hub/core/lifecycle.py` 经验证的严格回退策略），仅在真实语法错误或插件段出现不支持结构时 Fail-Closed。
> **P7 `permissions.deny` 匹配语义**：仅当规则匹配**整个可执行文件**（如 `git`、`python3`、`Bash(git)`、`Bash(git:*)`、`Bash(python3:*)`）时判 `P7_CORE_CMD_DENIED`（`RED_BLOCK`）；子命令级安全禁令（如 `Bash(git push --force:*)`）绝不误报阻断，按 `GREEN_OK` 放行或仅在冲突时提示。

---

## 四、跨插件兼容矩阵（对齐 2026-12-25 生态基线）

| 组件 ID | 契约来源 | 基线版本 | 校验规则（不锁补丁号） | 失配降级说明 |
| :--- | :--- | :---: | :--- | :--- |
| `spec-guard` | `interface.json` | `2.0` | `major == 2` 且 `minor >= 0` | 降级回落 `spec-driven-development`，建议升级 `spec-guard` |
| `delegate` | `interface.json` | `1.15` | `major == 1` 且 `minor >= 15` | 降级回落 `code-reviewer`，建议升级 `delegate` |
| `agent-relay` | `interface.json` | `2.14` | `major == 2` 且 `minor >= 14` | 标示契约失配并提示升级 `agent-relay` |
| `kb` | `interface.json` | `1.0` | `major == 1` 且 `minor >= 0` | 静默跳过 `kb:ask`/`kb:save` 联动并提示升级 `kb` |
| `autopilot` | `.antigravity-plugin/.claude-plugin/.codex-plugin/plugin.json` 或 Tag | `0.2.2` | SemVer `>= 0.2.0, < 1.0.0` | 回落上游治理技能并提示升级 `autopilot-hub` |
| `arch-harness` | CLI `--version` / Tag | `0.4.0` | SemVer `>= 0.4.0, < 1.0.0` | 提示升级 `arch-harness` |
| `role-hub` | Tag / `pyproject.toml` | `0.1.0` | SemVer `>= 0.1.0, < 1.0.0` | 跳过网关联动提示并提示升级 `role-hub` |
| `agent-skills` | 三宿主 `plugin.json`（缺失时读目录元数据/Tag，仍缺失标 `OPTIONAL`） | `0.6.21` | SemVer `>= 0.6.21, < 1.0.0` | 标三宿主版本不对称或建议升级上游原版 |

---

## 五、三大输出 JSON Schema

### 5.1 `kelva.doctor_report/v1`

```json
{
  "schema": "kelva.doctor_report/v1",
  "kelvaVersion": "1.0.0",
  "offline": true,
  "readOnlyVerified": true,
  "severity": "YELLOW_CONFLICT",
  "exitCode": 1,
  "profile": "standard",
  "hosts": {
    "agy": { "schemaStatus": "PASS", "enabledPlugins": ["delegate"], "retiredFound": [] },
    "claude": { "schemaStatus": "PASS", "enabledPlugins": ["delegate"], "retiredFound": [] },
    "codex": { "schemaStatus": "OPTIONAL", "enabledPlugins": [], "retiredFound": [] }
  },
  "findings": [
    {
      "code": "P6_RULE_CONTRADICTION",
      "severity": "YELLOW_CONFLICT",
      "host": "repo",
      "location": "AGENTS.md:42",
      "summary": "检测到肯定式跳过测试指令，与生态红线冲突",
      "remediation": "改为明确测试门禁要求或使用策略 A/B/D",
      "evidence": { "ruleTag": "skip_tests" }
    }
  ],
  "surfaceSummary": { "diskEstTokens": 4200, "skillCollisionCount": 0 },
  "manualAuthChecklist": ["gh auth status", "delegate review backend auth", "browser permission"]
}
```

### 5.2 `kelva.tx_manifest/v1`（事务快照清单）

```json
{
  "schema": "kelva.tx_manifest/v1",
  "txId": "20261225T235000Z-a1b2c3",
  "scope": "global",
  "strategy": "A",
  "state": "COMMITTED",
  "exitCode": 0,
  "createdAt": "2026-12-25T15:50:00Z",
  "files": [
    {
      "logicalPath": ".claude/CLAUDE.md",
      "existedBefore": true,
      "mode": "0o644",
      "beforeSha256": "<64hex>",
      "afterSha256": "<64hex>",
      "backupRelPath": "files/<sha256_16_of_logical_path>.bak"
    }
  ],
  "pluginTransitions": [
    { "host": "claude", "plugin": "some-conflicting-plugin", "before": "enabled", "after": "disabled", "method": "cli", "intentRecorded": true, "confirmed": true }
  ],
  "skippedActions": []
}
```

- `scope` 枚举：`global` 或 `repo`（策略 B 单仓沙箱）。
- `files[]` **仅允许包含纯规则 `.md` 文件**（严禁整文件备份含敏感字段的 JSON/TOML 配置）；`backupRelPath` 使用 `sha256(logicalPath)[:16]` 避免扁平命名碰撞。
- `pluginTransitions[].before/after` 合法枚举：`absent` / `disabled` / `enabled`，明确区分「原本未安装」与「已安装但停用」。
- 回滚验证准则：先确认每个 `files[]` 当前 `sha256 == afterSha256`（防覆盖新编辑），再恢复至 `existedBefore` / `beforeSha256`；`pluginTransitions[]` 按逆序经官方 CLI 恢复并复核状态（缺 CLI 必判 `ROLLBACK_FAILED_MANUAL_RECOVERY`）。

### 5.3 `kelva.smoke_report/v1`

```json
{
  "schema": "kelva.smoke_report/v1",
  "mode": "offline",
  "host": "agy",
  "overallStatus": "PASS",
  "exitCode": 0,
  "probes": [
    {
      "id": "0A",
      "status": "PASS",
      "judges": {
        "BANNER_EXACT_MATCH": "PASS",
        "SKILL_CAP_AND_DEDUP": "PASS",
        "READONLY_TOKEN_WATCH": "PASS"
      },
      "reasonCodes": [],
      "evidence": { "skillReads": [], "totalTokens": 12000 }
    }
  ],
  "rollbackRecommended": false,
  "rollbackCommand": null
}
```

> 另：`manifest` / `install --dry-run` / `reconcile --dry-run` / `uninstall` 均输出稳定 JSON（`kelva.manifest_result/v1`、`kelva.tx_plan/v1`），含 `schema`、`exitCode`、`changedPaths` 与 `unifiedDiff` 摘要。

### 5.4 V1.1 插件管理输出 Schema

- `kelva.status_report/v1`（`kelva status` / `kelva list`）：含 `kelvaVersion`、`availableHosts`、`components[]`（`id`、`kind`、`profiles`、`summary`、`recommendedFor`、`hostStates`、`cliState`、`contractOk`、`installedVersion`、`expectedTag`、`manualInstallCommand`）与 `exitCode`。
  - 可选的 `components[].hostEvidence` 按宿主列出安装元数据状态 `metadata`（`found` 有明确包版本、`unknown` 未确认、`ambiguous` 多候选）、`packageVersion`、`interfaceVersion` 和 `contractOk`。未知值为 `null`。原 `hostStates` 保留配置及预检状态，缓存仅辅助展示，不参与安装、升级或降级判定。
  - 仅当各已配置或已观测宿主的包版本均可确认且一致，或 CLI 返回可识别版本时，`installedVersion` 才有值。仅检测到 CLI 时为 `null`。状态查询不证明插件已加载或服务运行正常。
- `kelva.manage_plan/v1`（`kelva add` / `remove` 预览）：含 `action`、`requestedIds`、`targetHosts`、`pluginOps[]`、`manualCliSteps[]`、`skippedHosts[]`、`postInstallNotes[]`、`txPlan`、`proceed`、`exitCode`、`errorCode`、`message`。
- `kelva.manage_result/v1`（`kelva add` / `remove --yes` 执行回执，以及 `install` 编排失败中断回执）：含 `action`、`ownershipRecords[]`、`manualCliSteps[]`、`skippedHosts[]`、`postInstallNotes[]`、`txResult`、`exitCode`、`errorCode`、`message`。
- `kelva install` 对外 JSON 契约保持向后兼容：预览固定返回 `kelva.tx_plan/v1`（编排预览可选挂在 `pluginOrchestrationPlan`），成功执行固定返回 `kelva.tx_manifest/v1`（编排回执可选挂在 `pluginOrchestration`），并在编排后重新探测宿主真实启停状态写入受管块。

### 5.5 V1.2 交互向导与锁 SHA 升级 Schema

- `kelva.setup_plan/v1`（`kelva setup --json` 只读预览；禁止向 `stdout` 输出 TUI 帧）：含 `kitVersion`、`targetHosts`、`skippedHosts`、`toAdd`、`toRemove`、`addOps[]`、`removeOps[]`、`manualCliSteps[]`、`postInstallNotes[]`、`proceed`、`exitCode`、`errorCode`、`message`。交互模式支持纯标准库 `termios`/`tty` ANSI 勾选与非 TTY 纯编号降级，DAG 正逆向闭环，默认 `N` 取消，确认后复验 preflight 与台账并在单次 `global.lock` 内按「先 `remove` 后 `add`」执行并自动 `reconcile` 受管规则块。
- `kelva.upgrade_plan/v1`（`kelva upgrade [--dry-run] --json`）：含 `kitVersion`、`targetHosts`、`adopt`、`items[]`（`status` 取 `upgrade` / `adopt_upgrade` / `up_to_date` / `skipped_unmanaged` / `skipped_disabled` / `manual_migration_required`）、`pluginOps[]`、`manualCliSteps[]`、`skippedHosts[]`、`proceed`、`exitCode`、`errorCode`、`message`。严格依据 `ownership.json` 中有效受管记录（`createdByKelva=true`、`status="PASS"`、`detail!="removed"` 且含 40 位 `commit`）判定升级；默认跳过未纳管手工存量插件，`--adopt` 对 AGY 可直接纳管、对未受管 marketplace 的 Claude/Codex 前置分流 `manual_migration_required` 并给出完整手工迁移指令，绝不盲删用户共享 marketplace。
