# Kelva 技术架构文档（ARCHITECTURE v1.0）

> 本文档说明 **How**：目录分层、依赖边界、三宿主适配模型、CLI 优先事务边界、信任边界与跨仓算法借鉴策略。需求背景见 [PRD.md](./PRD.md)，唯一术语与错误码见 [GLOSSARY.md](./GLOSSARY.md)，数据协议见 [CONTRACTS.md](./CONTRACTS.md)。

---

## 一、三层架构与单向依赖

Kelva 采用与 `arch-harness` 一致的「契约核 + 薄适配壳 + 薄 CLI 入口」三层架构：

```mermaid
flowchart TB
  CLI["L3 · src/kelva/cli/<br/>参数解析 · 交互 4 选 1 · 退出码与 JSON 输出"]
  CORE["L1 · src/kelva/core/<br/>纯判定核（零 I/O · 不可变 dataclass）"]
  ADAPT["L2 · src/kelva/adapters/<br/>安全读盘 · 三宿主探测 · CLI 优先调用 · 事务快照与原子写"]

  CLI --> CORE
  CLI --> ADAPT
  ADAPT --> CORE
```

### 1.1 目录拓扑（目标仓库 `haigeerlab/kelva`）

```text
kelva/
  src/kelva/
    core/                      # L1 纯判定核：禁 I/O、os、subprocess、shutil、urllib、Path.resolve()
      models.py                # 不可变 dataclass、枚举与统一 DiagnosticFinding
      manifest.py              # kelva.json 校验、锁版本检查、Profile/子集解析、受管块渲染（<=30行）
      managed_block.py         # 哨兵解析、LF 正文 sha256 计算、篡改检测、幂等替换/移除
      host_schema.py           # 三宿主配置 Schema 白名单探针（未知结构 Fail-Closed）
      contracts.py             # interface.json 主/次版本兼容与 SemVer 范围判定
      conflicts.py             # Skill Jaccard 碰撞、否定窗规则对撞、deny 规则与退役残影判定
      tx_planner.py            # 预检分级分流、A/B/C/D 变更计划生成与幂等 reconcile 规划
      smoke_normalize.py       # stream.jsonl / transcript.jsonl 归一化（纯内存）
      smoke_rules.py           # 5 题探针断言 + 3 条机械裁判
      redact.py                # 隐私/绝对路径/密钥静态拦截与脱敏
      report.py                # doctor/tx/smoke 报告组装与中文文本渲染
    adapters/                  # L2 薄 I/O 适配壳：统一收敛边界安全与外部调用
      fs_safe.py               # Path.resolve()+is_relative_to 防 symlink 逃逸、原子 tmp+fsync+rename
      host_probe.py            # 探测三宿主配置文件、插件目录、规则文件与可选目标仓规则
      runtime_probe.py         # 受控子进程探测 python3/node/git/gh/ruff/arch-harness 版本
      host_cli.py              # CLI 优先插件启停适配（缺 CLI 诚实 SKIPPED + 手工命令）
      tx_store.py              # 事务快照目录读写、SHA-256 校验、锁文件与回滚恢复
      online_check.py          # 仅显式 --online 触发的只读远端版本核查（无网标 SKIPPED）
      live_smoke.py            # 仅显式 --run-live 触发的宿主只读探针运行器（超时 killpg）
    cli/                       # L3 薄入口壳
      main.py                  # argparse 子命令分发、交互提示（默认 D）与退出码映射
  manifests/
    kelva.json                 # 官方默认声明式清单（强锁 40 位 commit SHA，tag 仅作可读标注）
  tests/
    unit/                      # L1 core/ 纯单测（分支覆盖率 >= 95%）
    integration/               # 临时隔离 HOME + 假业务仓正反双链路测试
  scripts/
    vm-verify/                 # Dockerfile + 容器一键验收脚本 + macOS VM 验收清单
  docs/                        # L1/L2 核心真源
  spec/                        # L3 能力图与模块合同
```

---

## 二、核心机制设计

### 2.1 隔离根目录与定位环境变量解析（零触碰真实宿主）

所有适配层路径均经单一路径解析函数派生，优先级为：

1. CLI 显式 `--home <dir>`（开发、单测与容器验收首选）；
2. 环境变量 `KELVA_HOME_OVERRIDE`（仅供测试夹具注入）；
3. 默认 `Path.home()`（仅真实用户交互运行）。

仅允许读取以下 4 个定位环境变量：`KELVA_HOME_OVERRIDE`、`KELVA_STATE_DIR`、`XDG_CONFIG_HOME`、`CODEX_HOME`。当处于隔离模式（显式 `--home` 或设置 `KELVA_HOME_OVERRIDE`）时，**强制校验** `XDG_CONFIG_HOME`、`CODEX_HOME` 与 `KELVA_STATE_DIR` 解析后均落在授权根目录内；若指向授权根外则立即拒绝执行（`exit 2`），防止隔离测试穿透至真实宿主。

事务快照默认存放在 `<resolved-home>/.kelva/tx/`（策略 B 单仓沙箱强制重定向至 `<repo>/.kelva/tx/`，目录权限 `0o700` / 文件权限 `0o600`）。**并发排他锁与可覆写快照目录解耦**：全局模式固定单锁 `<resolved-home>/.kelva/locks/global.lock`，策略 B 固定单锁 `<repo>/.kelva/locks/repo.lock`（彻底避免部分重叠目标集合拿到两把不同锁，也防止不同 `KELVA_STATE_DIR` 并发踩踏同一宿主目标）。

### 2.2 三宿主探测边界与白名单最小提取

| 宿主 ID | 探测对象（仅限允许路径与字段） | 严禁落盘 / 输出 |
| :--- | :--- | :--- |
| `agy` | `<home>/.gemini/GEMINI.md`；`<home>/.gemini/config/config.json` 中 `plugins` 字段；`<home>/.gemini/config/plugins/*/skills/*/SKILL.md`、`.antigravity-plugin/plugin.json` 及 `interface.json` | `userSettings`、认证凭据、会话历史库 |
| `claude` | `<home>/.claude/CLAUDE.md`；`<home>/.claude/settings.json` 中 `enabledPlugins` 与 `permissions.deny`；`<home>/.claude/plugins/*/skills/*/SKILL.md`、`.claude-plugin/plugin.json` 及 `interface.json` | API Key、`credentials.json`、聊天记录 |
| `codex` | `<codex_home>/AGENTS.md`（默认 `<home>/.codex`）；`<codex_home>/config.toml` 中 `[plugins.*]` 与白名单标量键；`<codex_home>/plugins/*/skills/*/SKILL.md`、`.codex-plugin/plugin.json` 及 `interface.json` | `auth.json`、Token、会话缓存 |
| 关联配置 | `<xdg_config_home>/delegate/config.json` 中仅 `review_backend` / `review_backend_by_host` 键 | 任意其他 `~/.config/` 文件 |

> **Fail-Closed 与解析诊断分工**：适配层将解析结果区分为三态——① 语法损坏（JSON/TOML SyntaxError）→ `P2_CONFIG_CORRUPTED`；② 已解析但结构/字段类型不符合白名单 → `P2_HOST_SCHEMA_UNKNOWN`；③ Python 3.10 下受限解析器不支持的非预期插件段语法 → `P2_HOST_SCHEMA_UNKNOWN`。三者均属 `RED_BLOCK`（`exit 2`），彻底阻断后续写盘层。进程内解析后**立即仅提取白名单键并丢弃其余对象**，绝不写入日志、快照或报告。

### 2.3 CLI 优先与规则文件原子写盘双轨边界

1. **宿主插件安装/启停（唯一变更入口）**：一律经 `adapters/host_cli.py` 调用各宿主官方 CLI（固定参数数组 `shell=False`、显式加 `--` 分隔符防前导 `-` 参数注入、超时 `killpg` 清理）；若本机缺少对应 CLI，诚实记录 `SKIPPED` 并输出等价手工命令。**V1 严禁直接改写宿主 JSON/TOML 配置，也严禁手搓复制文件进宿主私有缓存目录。**
2. **规则文件原子事务写盘**：Kelva 自身仅写入：① 三宿主全局规则 `.md` 或单仓规则 `.md` 文件中的内联受管块；② `<tx_dir>/<tx-id>/` 事务快照（仅含受影响纯规则 `.md` 备份与 `pluginTransitions` 逆操作台账，**绝不整文件备份敏感 JSON/TOML 配置**）。每次写入遵循「同目录临时文件 → `flush` + `os.fsync` → 保留原权限位 `copymode` → `os.replace` 原子替换 → 父目录 `fsync`」并复核写后 `sha256`。
3. **规则文件软链处理**：若目标规则 `.md` 本身是软链（如用户的 dotfiles 链接），V1 采用 **Fail-Closed 拒写**（不跟随写入仓外或未知 dotfiles 目标），明确报告真实路径并输出等价手工更新片段。

### 2.4 规则对撞防误报机制

借鉴离线轨迹审计的否定前缀窗口思路：对每一条规则行先在**句号/分号/换行与转折连词**（`但`/`不过`/`但是`/`except`/`unless`/`however`/`but`，**不在逗号/冒号处强切**，以免误伤「严禁在任何情况下，跳过测试」）处切分句段，再检查关键词（如 `auto-merge`、`skip test`、`noqa`、`跳过 Spec`）前方窗口内是否出现明确否定/禁止引导词（`严禁`/`禁止`/`不得`/`绝不`/`不要`/`不允许`/`never`/`do not`/`must not`/`forbid`）。仅当同句段被否定引导时才判为正面红线放行；如「严禁跳过测试，但紧急时可跳过测试」会在转折处切开，后半句仍精准产出 `P6_RULE_CONTRADICTION`。

### 2.5 受管块动态渲染与零耦合算法借鉴

- **受管块算法**：`core/manifest.py` 按「实际 `effective_components`（区分已启用且契约兼容 vs 已启用但契约失配已降级）+ 可用 `fallbackSkills` + 宿主 ID」确定性渲染压缩仲裁条目；未装或失配降级插件对应域自动输出其回落条款。渲染后强制经过 `len(lines) <= 30` 与 `redact.assert_no_private_leak()` 双重校验。
- **跨仓算法借鉴（零运行时耦合）**：参考 `arch-harness-bench/tools/harness_audit/` 中 4 层表面积统计、CJK bigram + ASCII 分词 Jaccard 碰撞、防 symlink 逃逸与 `stream.jsonl` / `transcript.jsonl` 归一化思路，在 Kelva 仓内以纯标准库独立实现，不产生任何对 `arch-harness-bench` 的运行时路径依赖。

---

## 三、信任边界与威胁模型

| 威胁面 | 攻击/故障向量 | 防护控制 |
| :--- | :--- | :--- |
| **宿主配置破坏** | 宿主升级变更 JSON/TOML Schema 后盲写 | P2 白名单 Fail-Closed + 事务快照 + 自动回滚 |
| **用户规则被抹除** | 升级/重装静默覆盖受管块外内容或用户手改内容 | 哨兵外一字节不动；块内 LF `sha256` 篡改检测停手展示 diff |
| **恶意供应链源** | 清单指向浮动 `main`/`latest` 或 `curl \| bash` | `manifest.py` 拒绝无锁 ref，仅允许 40 位小写 hex `commit` |
| **Symlink 逃逸** | 夹具/插件含指向外部的软链，或目标规则 `.md` 为 dotfiles 软链 | `fs_safe.py` 强制 `resolve()` + `is_relative_to()` 拒越界软链；目标规则软链 Fail-Closed 拒写 |
| **命令注入与失控子进程** | 仓名/前导 `-` 插件名拼进 shell 或子进程挂死 | 统一 `subprocess.run([..., "--", arg], shell=False)` + `start_new_session=True` + 超时 `os.killpg`；手工恢复指令用 `shlex.quote()` |
| **隐私/密钥泄漏** | 诊断报告或快照夹带敏感字段 | 报告证据与恢复数据分离：报告必经 `redact.py` 脱敏且禁绝对路径；快照仅存纯规则 `.md` 原文（绝不存敏感 JSON/TOML），人工恢复路径仅印至终端 stderr |
| **并发写踩踏** | 两个终端以不同 `KELVA_STATE_DIR` 同写同一宿主目标 | 写锁路径由规范化目标作用域哈希派生（与快照目录分离），`fcntl.flock` 非阻塞抢锁失败即 `exit 2` |
| **未验证假绿** | 缺 CLI/登录态却报 `smoke PASS` | 严格 7 态枚举，缺环境诚实标 `BLOCKED` / `SKIPPED` |
