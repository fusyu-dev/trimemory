# TriMemory

[English](./README.md) | [简体中文](./README.zh-CN.md)

[![Platform: macOS](https://img.shields.io/badge/platform-macOS-000000?logo=apple)](./README.zh-CN.md#运行环境要求)
[![Python 3.9+](https://img.shields.io/badge/python-3.9%2B-3776AB?logo=python&logoColor=white)](./pyproject.toml)
[![Zero Dependencies](https://img.shields.io/badge/dependencies-零第三方依赖-0f6b5b)](./pyproject.toml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](./LICENSE)

**TriMemory** 是一套面向 macOS 编程 Agent（**Antigravity**、**Codex**、**Claude Code** 及任意 **MCP** 客户端）的本地优先、三级明文（`L0 / L1 / L2`）个人工程记忆系统。

它不把你的工程经验锁进黑盒云端向量库，而是将对话复盘、排障结论与显式偏好提炼为**透明可读的本地 Markdown 文件 + SQLite FTS5 全文索引**——后端零第三方依赖，内置 `#nomem` 隐私拒记、多客户端 L0 视图隔离、中英双语 Web 工作台与标准 stdio MCP 服务。

![TriMemory Web 工作台 — L0/L1/L2 记忆分层树](./docs/screenshots/zh/memory-tree.png)

---

## 系统架构

```mermaid
flowchart LR
  S["Agent 会话日志<br/>(Antigravity · Codex · 手动)"] -->|Stage-1 采集 / 主动记忆| L2["L2 · 原始单篇档案<br/>notes/ · rollouts/ · runbooks/<br/>+ SQLite FTS5"]
  L2 -->|Stage-2 局部归并<br/>+ 守恒安全门禁| L1["L1 · 主题经验手册<br/>MEMORY.md (# Task Group)"]
  L2 -->|高频提炼晋升| RB["L2 · 标准运维手册<br/>runbooks/&lt;slug&gt;/SKILL.md"]
  L1 -->|薄指针路由 + 规则| L0["L0 · 单一真源三视图<br/>summary_shared.md<br/>+ AGY/Codex 专属叠加"]
  L0 -->|受控块同步<br/>23 KB 展开预算保护| H["宿主 AGENTS.md<br/>Antigravity · Codex"]
  L0 & L1 & L2 -->|读 / 检 / 写| MCP["MCP 服务 (stdio)<br/>+ CLI + Web UI (:18930)"]
```

### 三级渐进式召回

| 层级 | 文件位置 | 职责 |
| :--- | :--- | :--- |
| **L0 · 常驻路由与硬红线** | `index/summary_shared.md`、`summary_agy.md`、`summary_codex.md` | 跨项目工程红线、个人偏好与薄项目路由表。由共享底座 + 各客户端 JSON 专属规则源确定性编译，同步至宿主 `AGENTS.md` 受控块并受 **23,000 字节**展开预算保护。 |
| **L1 · 主题经验手册** | `MEMORY.md` → `knowledge_base/memory.md` | 按项目/领域组织的 `# Task Group:` 章节。Stage-2 采用**局部增量归并**，未触及章节字节完全不变，并执行单章正文守恒门禁。 |
| **L2 · 原始档案与运维手册** | `notes/`、`rollouts/`、`runbooks/<slug>/SKILL.md`、`storage/memory.sqlite` | 有证据锚点的会话复盘、排障笔记与标准运维手册包（自动保护同目录附属脚本）。 |

---

## 核心特性

- **零第三方依赖**：后端 100% Python 标准库（兼容 macOS 自带 `/usr/bin/python3` 3.9+），前端零构建纯 HTML/CSS/JS。
- **全栈中英双语支持**：
  - Web 工作台顶部内置 `EN / 中` 实时切换。
  - `config.json` 支持配置 `language`（`auto` / `en` / `zh`），灵活控制 Stage-1/Stage-2 提炼与归并的记忆输出语言。
  - 混合检索内置中英双语技术同义词扩展、FTS5 `trigram`、短词 `LIKE` 与 Quorum 降级（原生支持双字中文与 `C++` 等符号词）。
- **内置 5 种 LLM 驱动（Stage-1 与 Stage-2 独立配置）**：
  - `openai-responses`（`/v1/responses`）
  - `openai-chat`（`/v1/chat/completions`）
  - `codex-cli`（`codex exec`）
  - `claude-cli`（`claude -p`）
  - `agy-cli`（`agy`，支持 `stream-json` `stdin` 传输与工具隔离）
- **严格隐私与防递归机制**：
  - 消息中写 `#nomem`（自动排除代码块与行内代码）或执行 `trimemory ignore` 立即拒记并清理未归并草稿。
  - Stage-1 写入前与 Stage-2 发布前二次复核隐私状态；所有 CLI Provider 强制注入 `TRIMEMORY_INTERNAL=1` 与首行 `#nomem` 防止递归采集。
- **零模型离线治理与评测**：
  - `trimemory audit [--fix]` 零模型开销巡检并修复 L0→L1→L2 断链、补挂互证孤岛、检测 L0 近重复规则、超长章节（`> 4,000` 字）、宿主机失效路径与 30 天冷档案。
  - `trimemory eval --mode search` 自测本地检索 Recall@K / MRR；`trimemory eval` 在临时沙盒内离线回放评测归并质量。
- **多 Agent 记忆导入器（CLI + 可视化导入面板）**：
  - 自动探测并解析本机既有记忆/规则文档：**Claude Code**（`~/.claude/projects/*/memory/*.md`、`CLAUDE.md`、`.claude/rules/`）、**Codex**、**Windsurf**、**Cursor**（`.cursor/rules/*.mdc`、`.cursorrules`）、**Cline / Roo Code**（`Rules`、`memory-bank/`）、**OpenCode / Gemini CLI / Copilot** 以及任意 Markdown/项目目录。
  - 针对无本地明文库的云端 Agent（**ChatGPT**、**Claude 网页版**、**Gemini 桌面端/网页版** 等），支持直接粘贴导出文本/JSON 或拖拽多个 `.md` / `.mdc` / `.txt` / `.json` 文件，内置自动密钥脱敏、幂等去重、预览与元数据编辑及导入前自动备份。
- **本地 Web 工作台与 stdio MCP 服务**：
  - `trimemory ui --detach` 启动仅监听回环（`127.0.0.1:18930`）的可视化管理面板，支持 L0/L1/L2 分层树、多视图规则编辑、23 KB 容量水位条、归并快照红绿 Diff 抽屉、无写盘预览、巡检治理、可视化**外部记忆导入**面板、**Stage-1 / Stage-2 模型驱动配置**（支持零 Token 连通性检测与预设套用）以及 macOS `launchd` 调度热更新。
  - `trimemory mcp [--read-only]` 提供 5 个标准 MCP 工具（`memory_get_context`、`memory_read_group`、`memory_search`、`memory_show`、`memory_save_note`）。

---

## 工作台界面预览

> 执行 `trimemory ui --detach` 即可启动本地中英双语工作台（`http://127.0.0.1:18930/`，顶部支持 `EN / 中` 实时切换）。

### 核心规则（`L0`）与 23 KB 预算水位
基于「跨端通用底座 + 客户端专属规则源」单一真源编译多端视图，实时展示宿主 `AGENTS.md` 同步目标与展开字节预算水位。

![核心规则（L0）与 23 KB 预算水位](./docs/screenshots/zh/core-rules.png)

### Stage-1 / Stage-2 模型驱动与记忆健康巡检
独立配置采集提炼（Stage-1）与归并浓缩（Stage-2）所使用的 HTTP API 或本地 CLI 驱动，支持零 Token 连通性检测、零模型断链/孤岛巡检以及高频 Runbook 一键晋升。

![Stage-1 / Stage-2 模型驱动与记忆健康巡检](./docs/screenshots/zh/model-providers.png)

### 外部多 Agent 记忆导入
自动探测本机 Claude Code、Codex、Windsurf、Cursor、Cline / Roo Code、OpenCode / Gemini CLI 的既有记忆与规则文档，也支持粘贴/拖入导出文本，内置密钥脱敏与无写盘预览。

![外部多 Agent 记忆导入](./docs/screenshots/zh/import-memories.png)

---

## 运行环境要求

- **仅支持 macOS**（后台调度基于 `launchd`，文件并发锁基于 POSIX `fcntl.flock`）。
- **Python 3.9+** 且 SQLite 支持 **FTS5 `trigram`**（macOS 自带 `/usr/bin/python3` 与 Homebrew Python 均原生满足）。
- Stage-1/Stage-2 提炼与归并需要任一 LLM 驱动（OpenAI API / 兼容接口，或本机已登录的 `codex` / `claude` / `agy` CLI）。只读检索、`note`、`audit`、`mcp` 与 Web UI 无需大模型即可离线使用。

---

## 快速开始

### 1. macOS 安装

```bash
git clone https://github.com/fusyu-dev/trimemory.git
cd trimemory

# 预览安装计划（不改动任何文件）
./install.sh --dry-run

# 同步运行包到 ~/.local/opt/trimemory（规避 macOS ~/Documents TCC 拦截）
# 并创建 CLI 软链 ~/.local/bin/trimemory
./install.sh
```

> 也支持通过 [`pyproject.toml`](./pyproject.toml) 使用 `pipx install .` 或 `pip install -e .` 安装。推荐使用 `./install.sh`，它会自动避开 `~/Documents` 的 TCC 限制，并将 Skill 同步至已存在的 `~/.gemini/config` 和 `~/.codex` 目录。

确保 `~/.local/bin` 在你的 `PATH` 中：

```bash
export PATH="$HOME/.local/bin:$PATH"
```

### 2. 配置模型驱动

`install.sh` 会在 `~/.trimemory/config.json`（权限 `0600`）不存在时自动生成默认配置。支持在 Web UI（**调度与隐私 → Stage-1 / Stage-2 模型驱动配置**，含预设套用与零 Token 连通性检测）中可视化修改并即时生效，也可直接编辑 `config.json`（完整 5 驱动示例见 [`config.example.json`](./config.example.json)）：

| 驱动 `type` | 传输方式 | 示例 `model` | 鉴权方式 |
| :--- | :--- | :--- | :--- |
| `openai-responses` | `POST /v1/responses` | `gpt-6-luna` / `gpt-6.2-sol` | `OPENAI_API_KEY`（或自定义 `api_key_env`） |
| `openai-chat` | `POST /v1/chat/completions` | `gpt-6-luna` / `gpt-6.2-sol` | `OPENAI_API_KEY`（或自定义 `api_key_env`） |
| `codex-cli` | `codex exec` | `gpt-6.2-sol` | 复用本机 Codex CLI 登录态 |
| `claude-cli` | `claude -p` | `claude-sonnet-5-5` / `claude-opus-5-5` | 复用本机 Claude CLI 登录态 |
| `agy-cli` | `agy`（`stream-json`） | `gemini-4-hydrogen-medium` / `gemini-4-neon-medium` | 复用本机 Antigravity CLI 登录态 |

可在 `~/.trimemory/config.json`（或 Web UI 调度卡片中）设置 `"language"` 为 `"auto"`（默认：跟随会话语言）、`"en"` 或 `"zh"`。

### 3. 立即体验

```bash
# 快速写入一篇 L2 笔记（零模型开销，立即可检）
trimemory note --title "SQLite WAL 备份规范" --body "使用 sqlite3 在线 .backup API，避免直接拷贝运行中的 .db 文件。"

# 主动立即记住一条偏好或规则（Stage-1 + 快路径归并 + 同步）
trimemory remember --instruction "自动化测试必须运行在隔离的临时沙盒目录中。"

# 跨磁盘 Markdown 与 SQLite 检索
trimemory search "SQLite 备份" --limit 8

# 探测并从其他 Agent 本地记忆文档或导出文本导入记忆
trimemory import --detect
trimemory import --from claude_code --dry-run
trimemory import --from auto --consolidate
pbpaste | trimemory import --from chatgpt --stdin --dry-run

# 渐进切片深读详情
trimemory show "<id-or-slug>" --outline

# 启动双语可视化工作台（http://127.0.0.1:18930/）
trimemory ui --detach
```

### 4. 可选：启用 macOS 后台调度与宿主指令同步

```bash
# 预览宿主 AGENTS.md 受控块同步计划
trimemory sync-instructions --dry-run
trimemory sync-instructions

# 注册 macOS launchd 后台定时任务（每 30 分钟扫描 + 每日 04:00 归并）
./install.sh --enable-launchd

# 可选：注册 Web UI 常驻保活服务
./install.sh --enable-ui-launchd
```

### 5. 可选：通过 MCP 接入其他客户端

在任意支持本地 stdio MCP 的客户端中配置：

```json
{
  "mcpServers": {
    "trimemory": {
      "command": "/Users/<你的用户名>/.local/bin/trimemory",
      "args": ["mcp"]
    }
  }
}
```

需要严格只读模式时，将 `args` 设为 `["mcp", "--read-only"]`（隐藏写入工具且不写 `recall_count`）。

---

## 常用 CLI 速查

| 命令 | 说明 |
| :--- | :--- |
| `trimemory remember --instruction TEXT` | 主动提炼、归并并立即同步一条偏好/规则/事实 |
| `trimemory note --title T --body B` | 零模型保存待归并 L2 笔记 |
| `trimemory search QUERY [--for-agent agy\|codex\|shared]` | 混合检索（含行号与标题定位锚点） |
| `trimemory show ID_OR_SLUG [--outline\|--section\|--lines\|--around]` | 渐进切片深读 L2 详情 |
| `trimemory scan [--agent all\|agy\|codex] [--quiet-noop]` | 扫描闲置对话提炼为 L2 档案 |
| `trimemory consolidate [--if-dirty] [--dry-run] [--compact-group TITLE]` | 归并待处理 L2 变更，或定向压缩/拆分超长章节 |
| `trimemory promote ID_OR_SLUG... [--supersede-sources] [--dry-run]` | 将高频 L2 复盘/排障提炼晋升为 `runbooks/<slug>/SKILL.md` |
| `trimemory sync-instructions [--dry-run]` | 将 L0 视图同步至 `<!-- BEGIN TRIMEMORY -->` 受控块 |
| `trimemory audit [--fix] [--include-unscoped] [--purge-noise] [--archive-cold]` | 零模型断链修复、孤岛挂接、去重与冷档案治理 |
| `trimemory eval [--mode search\|consolidation\|all]` | 检索 Recall/MRR 自检或沙盒离线归并评测 |
| `trimemory ignore / unignore --session ID` | 排除或恢复指定会话的采集权限 |
| `trimemory ui [--port 18930] [--detach] [--no-open] [--stop]` | 启停本地双语 Web 工作台 |
| `trimemory mcp [--read-only] [--default-view shared\|agy\|codex]` | 启动 JSON-RPC stdio MCP 服务 |
| `trimemory reindex / backup / restore --from PATH / status` | 索引重建、瘦身在线备份、恢复与健康状态总览 |

---

## 文档导航

- [架构与实现契约 (中文)](./docs/ARCHITECTURE.zh-CN.md) | [Architecture & Contracts (EN)](./docs/ARCHITECTURE.md)
- [设计取舍说明 (中文)](./docs/DESIGN.zh-CN.md) | [Design Decisions (EN)](./docs/DESIGN.md)
- [历史 Codex 记忆迁移指南](./docs/MIGRATION.md)
- [Agent Skill (中文)](./skills/trimemory/SKILL.zh-CN.md) | [Agent Skill (EN)](./skills/trimemory/SKILL.md)
- [贡献指南](./CONTRIBUTING.md) · [安全说明](./SECURITY.md)

## 开源协议

基于 [MIT License](./LICENSE) 开源。Copyright (c) 2026 `fusyu-dev`.
