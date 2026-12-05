# TriMemory 设计取舍说明

（[English Version](./DESIGN.md)）

本文记录 **TriMemory** 架构背后的核心工程取舍。

## 1. 为什么选择明文 Markdown + SQLite，而不是向量数据库

- **完全透明可审计**：所有偏好、工程红线、项目手册与运维 Runbook 均以标准 Markdown 存放在 `~/.trimemory/` 中，可直接做行级 Diff、`grep` 检索或人工审阅。
- **零外部依赖与零常驻负担**：通过 Python 标准库 + SQLite FTS5 `trigram` + 短词 `LIKE` + 双语技术同义词扩展 + Quorum 降级，无需 Embedding API 费用或向量库容器即可高效检索双字中文与代码符号（如 `C++`）。

## 2. 为什么采用 L0 / L1 / L2 三级分层，而不是平铺注入

- **L0 严格瘦身**：编程 Agent 对全局规则文件存在硬字节限制（例如 24 KB 截断）。将 L0 限定为跨项目硬红线与薄路由指针，可避免上下文膨胀与静默截断。
- **L1 承接项目深度**：单项目架构约束、踩坑记录和排障锚点下沉至 `MEMORY.md` 的 `# Task Group:` 章节，按需按行号或 MCP `memory_read_group` 精准读取。
- **L2 保留原始证据**：详细会话复盘、排障日志与含附属脚本的 Runbook 包留在 `notes/`、`rollouts/`、`runbooks/`，支持 `trimemory show` 渐进切片深读。

## 3. L0 单一真源与多客户端视图隔离

为 Antigravity、Codex 与 MCP 客户端各自手工维护 L0 必然产生漂移。TriMemory 将 `index/summary_shared.md` 作为唯一共享底座，叠加 `agy_only_rules.json` 与 `codex_only_rules.json` 确定性编译各端视图，并将“会话来源（`source_agent`）”与“适用范围（`applicability`）”彻底解耦。

## 4. 局部增量归并与确定性守恒门禁

每次归并都让模型重写整本 `MEMORY.md` 极易造成旧章节被意外删减。TriMemory 默认仅向模型输入全量目录索引与受影响章节正文，归并后原位拼接并由代码强制校验规则守恒、章节正文下限与 L1→L2 引用完整；超长章节的深度压缩或拆分交由显式 `--compact-group` 或 `--allow-shrink` 执行。

## 5. 锁解耦与 macOS TCC 运行包隔离

- Stage-2 调用大模型期间释放 `consolidate` 锁，写盘前重新复核基线哈希与记录版本，避免长耗时归并阻塞 `ignore` 或覆盖 Web UI 并发修改。
- `install.sh` 将运行包独立复制到 `~/.local/opt/trimemory` 再执行，避开 macOS `launchd` 访问 `~/Documents` 代码目录时的 TCC 权限拦截。
