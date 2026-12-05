---
name: trimemory
description: >-
  管理本地三级记忆（`~/.trimemory/`，CLI 为 `~/.local/bin/trimemory`）。仅在以下场景激活：（1）用户要求记住、修改、更正或废除偏好、规则、事实（`remember` / `note`）；（2）用户用自然语言要求排除或恢复会话采集（`ignore` / `unignore`，消息内 `#nomem` 自动处理，无需读取本 Skill）；（3）用户要求打开、查看或配置记忆面板与调度（`ui`）；（4）用户要求记忆健康巡检、断链/孤岛修复（`audit [--fix]`）、备份恢复（`backup` / `restore`）、手动扫描或归并（`scan` / `consolidate`）等运维。日常只读 L0→L1→L2 召回直接遵循全局 `AGENTS.md` 的 `<trimemory>` 受控块，无需读取本 Skill。
---

# TriMemory 本地三级记忆渐进召回与主动更新指南

（[English Guide](./SKILL.md)）

用户的跨项目全局红线与 `What's in Memory` 项目路由表已在全局规则（`AGENTS.md`）受控块（`<!-- BEGIN TRIMEMORY -->`）中加载。日常只读召回直接遵循受控块即可；涉及主动写入/废除记忆、会话隐私控制、健康巡检、备份恢复、手动采集/归并、面板运维或脱离 `AGENTS.md` 环境时按本指南操作。

## 1. 三级渐进召回（L0 → L1 → L2）

根目录：`~/.trimemory`（支持 `TRIMEMORY_HOME` 覆盖，CLI：`~/.local/bin/trimemory`）

1. **第 1 层 · L0 常驻路由总览（`index/summary_agy.md` · `index/summary_codex.md` · 共享底座 `index/summary_shared.md`）**
   - **按端选视图**：Antigravity 读 `index/summary_agy.md`，Codex 读 `index/summary_codex.md`，其他客户端统一读 `index/summary_shared.md`。
   - 先核对当前任务是否命中 `## What's in Memory` 列出的项目路径或领域主题。

2. **第 2 层 · L1 主题经验手册（`~/.trimemory/MEMORY.md` → `knowledge_base/memory.md`）**
   - 用 `grep -n "^# Task Group:" ~/.trimemory/MEMORY.md` 定位行号并按区间读取对应章节（注意核对章节顶部的 `[applicability]` 标记）。
   - 未命中路由时执行 `~/.local/bin/trimemory search "<关键词>" --for-agent <agy|codex|shared>` 兜底检索。

3. **第 3 层 · L2 原始单篇详情（`runbooks/` · `notes/` · `rollouts/` · SQLite）**
   - 按需读取章节末尾 `## 关联 L2 档案` / `## Linked L2 Records` 列出的磁盘文件。
   - 仅存于 `storage/memory.sqlite` 的历史记录须通过 `trimemory show "<id-or-slug>"` 调取。

## 2. 检索与渐进深读命令

```bash
~/.local/bin/trimemory search "<关键词>" --for-agent agy --limit 8
~/.local/bin/trimemory search "<关键词>" --workspace "<当前项目绝对路径>" --for-agent agy --limit 8
~/.local/bin/trimemory show "<record-id-or-slug>" --outline
~/.local/bin/trimemory show "<record-id-or-slug>" --section "<小节标题>"
~/.local/bin/trimemory show "<record-id-or-slug>" --lines 1:80
~/.local/bin/trimemory show "<record-id-or-slug>" --around "<关键词>" -C 6
~/.local/bin/trimemory show "<record-id-or-slug>"
grep -rn -i "<关键词>" ~/.trimemory/MEMORY.md ~/.trimemory/rollouts ~/.trimemory/notes ~/.trimemory/runbooks
```

按实际客户端选择 `--for-agent agy`、`--for-agent codex` 或 `--for-agent shared`（`shared` 同时排除 `agy_only` 与 `codex_only`）。

## 3. 主动立即记忆与随手笔记

用户明确要求立刻记住、更新、更正或废除某项偏好、准则或事实时：

```bash
~/.local/bin/trimemory remember \
  --instruction "<完整准确转述用户要求记住、更正或废除的内容>" \
  --workspace "<当前工作区路径，无则留空>" \
  --agent agy \
  --json
```

快速写入一篇待定时归并的普通 L2 笔记（零模型开销）：

```bash
~/.local/bin/trimemory note \
  --title "<简短标题>" \
  --body "<Markdown 正文>" \
  --category note \
  --workspace "<当前工作区路径>"
```

## 4. 会话隐私排除与恢复（`#nomem` / `ignore` / `unignore`）

- 消息正文中写独立 `#nomem`（代码块/行内反引号外）会自动跳过采集。
- 手动排除或恢复：

```bash
~/.local/bin/trimemory ignore --session "<conversation-id>" --agent agy --json
~/.local/bin/trimemory unignore --session "<conversation-id>" --agent agy --json
```

## 5. 打开与管理可视化面板（Web UI · `http://127.0.0.1:18930/`）

```bash
~/.local/bin/trimemory ui --detach          # 启动或复用并在默认浏览器打开
~/.local/bin/trimemory ui --detach --no-open # 后台静默启动
~/.local/bin/trimemory ui --stop            # 停止后台面板
```

支持中英双语实时切换、L0/L1/L2 分层浏览、多视图规则编辑、23 KB 展开容量监控、快照 Diff 抽屉、治理预演、可视化多 Agent 记忆导入（本机自动探测 + 导出文本/Markdown 拖拽）、Stage-1 / Stage-2 模型驱动可视化配置（`agy-cli` / `codex-cli` / `claude-cli` / `openai-responses` / `openai-chat` 及零 Token 连通性检测）、记忆输出语言配置（`auto` / `en` / `zh`）以及 `launchd` 调度热重载。

## 6. 常用运维与治理命令

```bash
~/.local/bin/trimemory status
~/.local/bin/trimemory import --detect
~/.local/bin/trimemory import --from auto --dry-run
~/.local/bin/trimemory import --from markdown --path "<本地目录或文件>" [--consolidate]
~/.local/bin/trimemory audit
~/.local/bin/trimemory audit --fix --include-unscoped
~/.local/bin/trimemory audit --purge-noise --prune-state --archive-cold --dry-run
~/.local/bin/trimemory promote <id-or-slug> [--supersede-sources] [--dry-run]
~/.local/bin/trimemory backup
~/.local/bin/trimemory restore --from "<完整备份目录>"
~/.local/bin/trimemory scan --agent all
~/.local/bin/trimemory consolidate --if-dirty
~/.local/bin/trimemory consolidate --dry-run
~/.local/bin/trimemory consolidate --compact-group "<Task Group 标题>"
~/.local/bin/trimemory eval --mode search --top-k 5
```

## 7. 安全护栏

- 严禁手改 `storage/memory.sqlite`；通过 `trimemory remember`、`note` 或 `ui` 操作。
- 自动化测试必须显式将 `TRIMEMORY_HOME` 指向临时沙盒目录。
- 仅在明确授权全量精简并备份后使用 `consolidate --allow-shrink`。
