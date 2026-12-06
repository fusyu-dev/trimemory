# TriMemory 架构与实现契约（v2.1.0）

（[English Version](./ARCHITECTURE.md)）

本文描述 **TriMemory**（`trimemory`）在 macOS 上的架构边界、数据布局、双管线契约、安全门禁与 CLI/MCP 接口。

## 1. 运行包与数据分离

- **运行平台**：仅支持 macOS（基于 `launchd` 定时调度、POSIX `fcntl.flock` 并发锁、Python `>= 3.9` 与 SQLite FTS5 `trigram`，零第三方运行依赖）。
- **个人数据目录**：按优先级 `CLI --home` > `TRIMEMORY_HOME` > `~/.trimemory/` 解析，与代码仓库完全隔离。
- **规避 macOS TCC 拦截**：`install.sh` 将 `bin/`、`src/`、`launchd/`、`skills/` 原子同步至 `~/.local/opt/trimemory`，并将 `~/.local/bin/trimemory` 软链指向该运行包，避免 `launchd` 访问 `~/Documents` 触发 TCC 权限报错。既有 `config.json` 完整保留，新建配置以 `0600` 权限创建。

## 2. 核心模块职责

| 模块 | 职责 |
| :--- | :--- |
| `cli.py` / `config.py` | CLI 路由、目录解析、双语输出配置 `language`（`auto`/`en`/`zh`）、Stage-1/Stage-2 独立驱动、采集/日程/同步目标 |
| `mcp_server.py` | 标准库 JSON-RPC stdio MCP 服务，提供 5 个工具（`memory_get_context`、`memory_read_group`、`memory_search`、`memory_show`、`memory_save_note`） |
| `adapters/` / `models.py` | 只读采集适配器 `AGYAdapter` 与 `CodexAdapter`（含 Git Worktree 主仓路径反解、`/swarm` 看板摘要、AGY 面向用户 `.md` Artifact 及 L2 离线直读热度提取） |
| `providers/` | 5 种结构化 LLM 驱动（`openai-responses`、`openai-chat`、`codex-cli`、`claude-cli`、`agy-cli`）、退避分类与 `provider_telemetry.jsonl` 遥测 |
| `strategies/three_tier.py` / `rules.py` | 中英双语提炼/归并契约、JSON Schema、L0 规则保护、`dedupe_l0_escaped_variants`、局部 L1 归并与 `--compact-group` |
| `pipelines/` / `eval_harness.py` | 分段窗口采集、带基线冲突复核的批量归并、主动 `remember` 快慢路径、Runbook 晋升与沙盒离线评测 |
| `hierarchy.py` | `# Task Group:` 解析、双语引用小节（`## Linked L2 Records` / `## 关联 L2 档案`）维护、单章正文守恒与多信号孤岛路由 |
| `storage/engine.py` / `storage/state.py` | 无锁只读与加锁写双轨、FTS5 多列加权检索（`bm25` + 双语同义词 + 短词 `LIKE` + Quorum 降级）、L0 三视图编译、瘦身在线备份与四锁协调 |
| `sync_targets.py` | `<!-- BEGIN TRIMEMORY -->` 幂等受控块同步、AGY `@[trimemory_agy](...)` 动态引用与 23,000 字节展开预算防护 |
| `output_link_audit.py` | 可选的 Antigravity `Stop` 钩子，校验代码块与普通行内代码外的本地 `file:///...#L...` 链接（350ms 预算、异常放行） |
| `ui/server.py` / `ui/static/` / `launchd_ctl.py` | 仅回环 `127.0.0.1:18930` REST API + 零构建中英双语工作台（`i18n.js`）+ `launchd` 调度热重载 |

## 3. 数据目录布局与 L0 单一真源

```text
~/.trimemory/
├── config.json                         # 驱动、语言、采集、日程与同步目标
├── index/
│   ├── summary_shared.md               # L0 共享底座（主读源）
│   ├── memory_summary.md               # 与共享底座同步的兼容镜像
│   ├── summary_agy.md                  # 共享底座 + agy_only_rules.json 编译视图
│   ├── summary_codex.md                # 共享底座 + codex_only_rules.json 编译视图
│   ├── agy_only_rules.json             # AGY 专属规则源
│   ├── codex_only_rules.json           # Codex 专属规则源
│   ├── general_tips.json               # 共享工程准则
│   ├── user_preferences.json           # 共享个人偏好
│   ├── consolidation_state.json        # 最近归并时间、变更摘要与处理 ID
│   └── .backups/                       # 归并前快照（自动保留最近 20 份）
├── MEMORY.md -> knowledge_base/memory.md
├── knowledge_base/memory.md            # L1 主题手册（# Task Group: 分章）
├── rollouts/  notes/  runbooks/        # L2 原始 Markdown 与手册包
├── archive/                            # 历史归档与迁移冲突
├── storage/memory.sqlite               # memories、memories_fts、pending_consolidations
├── backups/                            # 在线瘦身备份（剔除 FTS 并 VACUUM；保留 10 份）
└── sync/
    ├── state.json                      # 会话水位、隐私拒记与待重试同步标记
    ├── *.lock                          # consolidate、state、storage、consolidation 四锁
    ├── backups/                        # 修改宿主指令前的备份（保留 20 份）
    ├── logs/                           # scan、launchd、UI 与 provider_telemetry.jsonl
    └── ui.pid                          # 后台 Web UI 进程信息
```

## 4. 双管线与守恒门禁

### Stage-1：分段窗口采集与证据提炼
- 按文件 `mtime`、水位、隐私状态和 `idle_seconds`（默认 7200 秒，每次最多 4 个）筛选候选。
- 超长对话按 50,000 字符切分稳定槽位 `{key}@wN`，利用 `scan_window_cache` 跨 `mtime` 复用未变前序窗口并向后窗传递前序摘要。
- 执行四关契约：证据锚点留存、规则洁净度（不重复宿主静态规则；`scope=project` 强制清空 L0 规则）、客户端解耦（`source_agent` 不等同 `applicability`）及基于同项目活跃候选（最多 25 条）的证据驱动纠错。
- 区分可重试错误（5–60 分钟或 `Retry-After`）与非可重试错误（6–24 小时）指数退避。

### Stage-2：局部章节归并与安全门禁
- 输入完整活跃 L1 章节目录、受影响章节正文及针对 Tier-2 L0 待下沉候选的定向 `hygiene_context`；未触及章节由 `merge_l1_sections` 原位保留字节不变。
- `validate_l1_narratives` 禁止清空既有正文，且旧正文 `>= 120` 字时无同章显式废除依据不得缩至不足 50%。
- 大模型调用期间释放 `consolidate` 锁，写盘前重新取锁复核 `(l0_sha, l1_sha, views_sha, dirty_versions, superseded_versions)` 基线快照以防并发覆盖。
- 支持 `--dry-run` 零写盘预演、`--compact-group <标题>` 单章受控压缩/拆分（100% 保留 L2 引用链）以及授权后使用的 `--allow-shrink` 全量精简。

### 主动 `remember` 快慢路径
- 先经 Stage-1 规范化；满足 `scope=global`、空工作区、分类为 `preference`/`tip` 且有提取规则/有效废除/替代目标（未注入 Stage-2 覆盖）时，走本地确定性快路径合并与同步，省去 Stage-2 模型调用；其余走 `incremental_single` Stage-2。

## 5. 五种内置模型驱动与防递归

Stage-1 与 Stage-2 可独立配置以下任意驱动：

| 驱动 `type` | 协议 / 命令 | 默认配置（`AppConfig`） |
| :--- | :--- | :--- |
| `openai-responses` | `POST <base_url>/responses`（`text.format`） | Stage-1: `gpt-6-luna` · Stage-2: `gpt-6.2-sol` · `https://api.openai.com/v1` · `300s` |
| `openai-chat` | `POST <base_url>/chat/completions`（`response_format`） | `strict_schema: true` · `300s` |
| `codex-cli` | `codex exec --skip-git-repo-check --output-schema ...` | 复用本机 Codex CLI 登录 · `600s` |
| `claude-cli` | `claude -p --output-format json --json-schema ...` | 复用本机 Claude CLI 登录 · `600s` |
| `agy-cli` | `agy --disable-slash-commands --sandbox --settings ...` | `>=256B` 走 `stream-json` stdin、全工具禁用隔离与临时目录清理 · `1800s` |

所有 CLI 驱动均强制注入 `TRIMEMORY_INTERNAL=1`（`agy-cli` 另附 `AGY_MEMORY_INTERNAL=1`）并在提示词首行添加 `#nomem`，彻底杜绝递归采集。

## 6. 混合检索、离线治理与 MCP

- **混合检索**：FTS5 `trigram` 多列加权 `bm25`（`slug=6, title=8, summary=4, tags=2, workspace=1.5, raw=1`，跳过 JSON 序列化块）+ 短词参数化 `LIKE` + Pass 2 中英脚本切分/二元切片 + Pass 3 Quorum 降级 + 双语技术同义词扩展 + 有界热度乘数（`1.00–1.15`）。
- **即时隐私控制**：`ignore`/`unignore` 在短 `state` 锁下立即落盘，若 `consolidate` 锁忙则返回 `purge_deferred: true` 并在下次归并前自动清理草稿；Stage-1 写入与 Stage-2 发布前均复核隐私状态。
- **MCP（`trimemory mcp`）**：逐行 JSON-RPC stdio 服务，默认隔离端专属内容的 `shared` 视图；`--read-only` 隐藏写入工具并禁止修改 `recall_count`。
