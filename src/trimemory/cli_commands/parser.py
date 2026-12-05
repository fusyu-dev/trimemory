from __future__ import annotations

import argparse
from pathlib import Path

from ..models import VALID_CATEGORIES


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="trimemory",
        description="TriMemory: Local-first three-tier engineering memory for macOS coding agents",
    )
    parser.add_argument("--home", help="Memory home directory (overrides TRIMEMORY_HOME)")
    parser.add_argument("--json", action="store_true", help="以 JSON 输出")
    commands = parser.add_subparsers(dest="command", required=True)

    def command(name: str, help_text: str) -> argparse.ArgumentParser:
        child = commands.add_parser(name, help=help_text)
        # Accept global options before or after the subcommand without overwriting them.
        child.add_argument("--home", default=argparse.SUPPRESS, help=argparse.SUPPRESS)
        child.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help=argparse.SUPPRESS)
        return child

    p = command("remember", "立即提炼、归并并同步")
    p.add_argument("--instruction", required=True)
    p.add_argument("--workspace", default="")
    p.add_argument("--agent", default="manual")
    p.add_argument("--category", choices=VALID_CATEGORIES, default="")

    p = command("scan", "扫描闲置会话")
    p.add_argument("--agent", default="all")
    p.add_argument("--max-items", type=int)
    p.add_argument("--quiet-noop", action="store_true", help="无扫描处理、无错误且无变更时不输出 JSON")

    p = command("consolidate", "归并待处理记忆")
    p.add_argument("--if-dirty", action="store_true")
    p.add_argument("--allow-shrink", action="store_true")
    p.add_argument("--dry-run", action="store_true", help="零写盘模拟归并与门禁预检")
    p.add_argument("--compact-group", default="", help="定向压缩或拆分指定超载 L1 Task Group")
    p.add_argument("--max-batches", type=int, default=3, help="单次排空脏记录的最大批次数")

    p = command("sync-instructions", "同步全局指令块")
    p.add_argument("--target", default="all")
    p.add_argument("--dry-run", action="store_true")

    p = command("ui", "打开本地管理台")
    p.add_argument("--port", type=int, default=18930)
    p.add_argument("--no-open", action="store_true")
    p.add_argument("--detach", action="store_true", help="后台守护启动并返回 JSON")
    p.add_argument("--stop", action="store_true", help="停止后台运行的管理台")

    p = command("mcp", "启动本地 stdio MCP Server（供 Gemini App 等客户端接入）")
    p.add_argument("--read-only", action="store_true", help="严格只读模式，不暴露写入工具且不更新 recall_count")
    p.add_argument("--source-agent", default="gemini_app", help="写入记忆时的 source_agent 标识")
    p.add_argument("--default-view", choices=["shared", "agy", "codex"], default="shared", help="默认 L0 与 L2 视图")

    command("reindex", "从 Markdown 重建索引")

    p = command("backup", "创建在线一致性备份")
    p.add_argument("--dest")

    p = command("restore", "从在线一致性备份安全恢复")
    p.add_argument("--from", dest="source", required=True)

    p = command("migrate", "导入 Codex 记忆快照")
    p.add_argument("--source-home", default=str(Path.home() / ".codex"))
    p.add_argument("--legacy-state-path")
    p.add_argument("--force-rebuild", action="store_true")

    p = command("import", "从其他 Agent（Claude Code / Cursor / Windsurf / Cline / Codex / 导出文本 / Markdown）导入记忆")
    p.add_argument("--detect", action="store_true", help="探测本机已存在的受支持 Agent 记忆源（只读）")
    p.add_argument(
        "--from",
        dest="import_source",
        default="auto",
        help="导入来源：auto / claude_code / codex / windsurf / cursor / cline / opencode / markdown / chatgpt / claude_web / gemini_app / generic_text",
    )
    p.add_argument("--path", dest="import_path", default="", help="本地文件或项目/记忆目录路径（可选）")
    p.add_argument("--text", dest="import_text", default="", help="直接传入的导出文本/Markdown/JSON 内容")
    p.add_argument(
        "--stdin",
        dest="import_stdin",
        action="store_true",
        help="从标准输入读取导出文本或 JSON（如 pbpaste | trimemory import --from chatgpt --stdin）",
    )
    p.add_argument("--split", dest="split_mode", choices=["auto", "single", "headings", "bullets"], default="auto", help="文本拆分模式")
    p.add_argument("--category", choices=[c for c in VALID_CATEGORIES if c != "task_group"], default="", help="覆盖默认分类")
    p.add_argument("--workspace", default="", help="覆盖关联工作区路径")
    p.add_argument("--applicability", choices=["universal", "agy_only", "codex_only", "unknown"], default="universal", help="适用范围")
    p.add_argument("--tags", default="", help="附加标签（逗号分隔）")
    p.add_argument("--dry-run", action="store_true", help="仅预览可导入条目与去重状态，不写盘")
    p.add_argument("--no-backup", action="store_true", help="跳过导入前自动备份")
    p.add_argument("--force", action="store_true", help="即使内容未变化也强制覆盖更新")
    p.add_argument("--consolidate", action="store_true", help="导入完成后立即触发 Stage-2 归并")

    p = command("note", "创建待归并笔记")
    p.add_argument("--title", required=True)
    p.add_argument("--body", required=True)
    p.add_argument("--category", choices=VALID_CATEGORIES, default="note")
    p.add_argument("--tags", default="")
    p.add_argument("--workspace", default="")

    for name in ("ignore", "unignore"):
        p = command(name, "管理会话隐私排除")
        p.add_argument("--session", required=True)
        p.add_argument("--agent", default="")

    p = command("search", "全文检索记忆")
    p.add_argument("query")
    p.add_argument("--agent", default="")
    p.add_argument("--for-agent", choices=["", "agy", "codex", "shared"], default="")
    p.add_argument("--applicability", default="")
    p.add_argument("--category", default="")
    p.add_argument("--workspace", default="")
    p.add_argument("--limit", type=int, default=5)
    p.add_argument("--include-inactive", action="store_true")
    p.add_argument("--full", action="store_true", help="返回完整 summary 与 raw_memory 正文")

    p = command("show", "查看记忆详情或按需读取局部切片")
    p.add_argument("id_or_slug")
    p.add_argument("--outline", action="store_true", help="仅列出 Markdown 标题大纲与行号区间")
    p.add_argument("--section", default=None, help="仅读取匹配的小节标题内容")
    p.add_argument("--lines", default=None, help="读取 1-based 行区间 START:END")
    p.add_argument("--around", default=None, help="读取匹配关键词上下文窗口")
    p.add_argument("-C", "--context", dest="context", type=int, default=5, help="配合 --around 的上下行数")
    p.add_argument("--raw", action="store_true", help="输出未经折叠去重的底层完整记录字典")

    p = command("audit", "巡检或修复层级引用、孤岛、历史噪声、冷档案与会话状态")
    p.add_argument("--fix", action="store_true", help="确定性修复 L1 悬空引用并自动补挂同项目孤岛")
    p.add_argument("--include-unscoped", action="store_true", help="配合 --fix 一并补挂高置信无工作区孤岛")
    p.add_argument("--purge-noise", action="store_true", help="归档未被 L1 引用的测试噪声并校准历史元数据")
    p.add_argument("--materialize-linked", action="store_true", help="配合 --purge-noise 导出已挂接/高热的 SQLite 专存记录")
    p.add_argument("--prune-state", action="store_true", help="清理陈旧缺失文件跳过会话与历史冗余键（保留全部 ignored）")
    p.add_argument("--missing-max-age-days", type=int, default=30, help="配合 --prune-state 的缺失文件保留天数")
    p.add_argument("--archive-cold", action="store_true", help="安全归档超期零召回游离冷 L2 记录")
    p.add_argument("--cold-days", type=int, default=90, help="配合 --archive-cold 的最小冷置天数（默认 90 天）")
    p.add_argument("--include-linked-cold", action="store_true", help="配合 --archive-cold 一并包含已挂接 L1 的冷记录")
    p.add_argument("--dry-run", action="store_true", help="预览净化、归档或裁剪结果而不修改磁盘")

    p = command("promote", "将高频召回的 L2 复盘/排障记录提炼晋升为标准 Runbook")
    p.add_argument("record_ids", nargs="+", help="一条或多条待晋升的记录 ID 或 slug")
    p.add_argument("--slug", default="", help="指定生成的 runbook slug（可选）")
    p.add_argument("--title", default="", help="指定生成的 runbook 标题（可选）")
    p.add_argument("--supersede-sources", action="store_true", help="晋升后归档源记录并将 L1 引用重指向新 runbook")
    p.add_argument("--dry-run", action="store_true", help="预览生成的 Runbook Markdown 而不写盘")

    p = command("eval", "在临时隔离沙盒中离线评测归并门禁、模型对比或检索召回")
    p.add_argument("--mode", choices=["consolidation", "search", "all"], default="consolidation", help="评测模式")
    p.add_argument("--backup-stamp", default=None, help="指定 index/.backups/ 下的快照时间戳")
    p.add_argument("--sample-limit", type=int, default=None, help="抽样评测的最大记录数（consolidation 默认 3，search 默认 30）")
    p.add_argument("--queries", default=None, help="检索评测自定义黄金查询集 JSON 路径（可选）")
    p.add_argument("--top-k", type=int, default=5, help="检索评测 Recall@K / MRR 的 K 值")
    p.add_argument("--compare-model", default="", help="归并 A/B 对比候选模型名")
    p.add_argument("--compare-effort", default="", help="归并 A/B 对比候选推理力度")

    command("status", "查看存储、容量预算、遥测与后台运行状态")
    return parser
