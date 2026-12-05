from __future__ import annotations

import contextlib
import difflib
import hashlib
import inspect
import json
import os
import re
import shutil
import sqlite3
import stat
import tempfile
import time
import uuid
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator
from urllib.request import pathname2url

from ..config import resolve_memory_home
from ..hierarchy import (
    L0_FILE_REF_RE,
    L0_GROUP_REF_RE,
    L2RefItem,
    append_items_to_group_refs,
    applicability_compatible,
    match_task_group_for_auto_attach,
    match_task_group_for_record,
    norm_workspace,
    parse_l0_applicability_hints,
    parse_l0_workspace_group_hints,
    parse_l1_groups,
    prune_or_repoint_l1_refs,
    render_record_ref_item,
    validate_l1_narratives,
    workspaces_overlap,
)
from ..models import ConsolidationPatch, MemoryRecord, SafetyGateError, VALID_APPLICABILITIES
from ..rules import (
    bullet_key,
    find_near_duplicate_l0_rules,
    remove_bullets,
    section_bounds,
    section_bullets,
    section_rule_blocks,
    split_rule_blocks,
)
from ..sync_targets import prune_sync_backups
from .state import StateManager, _atomic_text, resolve_record_session, session_source_path


_COLUMNS = (
    "id", "source_agent", "slug", "category", "title", "workspace", "tags", "summary",
    "raw_memory", "source_file", "created_at", "updated_at", "consolidated_at", "recall_count",
    "last_recalled_at", "valid_from", "valid_to", "is_active", "clean_status", "applicability",
    "source_sha256", "transcript_path",
)
_MANAGED = {"rollout", "preference", "tip", "troubleshooting", "note", "runbook"}

_FTS_JSON_RAW_EXPR = "CASE WHEN substr(ltrim(new.raw_memory), 1, 1) = '{' THEN '' ELSE new.raw_memory END"
_FTS_LEGACY_TRIGGER_SIG = "substr(ltrim(new.raw_memory),1,1)='{'"
_CREATE_MEMORIES_AI_SQL = (
    "CREATE TRIGGER memories_ai AFTER INSERT ON memories "
    "WHEN new.is_active=1 AND new.clean_status='active' BEGIN "
    "INSERT INTO memories_fts(id,slug,title,tags,workspace,summary,raw_memory) "
    "VALUES(new.id,new.slug,new.title,new.tags,new.workspace,new.summary," + _FTS_JSON_RAW_EXPR + "); END"
)
_CREATE_MEMORIES_AU_SQL = (
    "CREATE TRIGGER memories_au AFTER UPDATE ON memories BEGIN "
    "DELETE FROM memories_fts WHERE id=old.id; "
    "INSERT INTO memories_fts(id,slug,title,tags,workspace,summary,raw_memory) "
    "SELECT new.id,new.slug,new.title,new.tags,new.workspace,new.summary," + _FTS_JSON_RAW_EXPR + " "
    "WHERE new.is_active=1 AND new.clean_status='active'; END"
)
_CLIENT_EXCLUDED_TAG = {"agy": "codex_only", "codex": "agy_only"}
_TAG_IN_PARENS_RE = re.compile(r"^[(\uff08]\s*`?(agy_only|codex_only)`?\s*(?:[)\uff09]|[,，;；:：\s—\-])")
_CJK_BOUNDARY_RE = re.compile(r"[\u4e00-\u9fff]+|[^\u4e00-\u9fff\s]+")
_CJK_CONNECTOR_RE = re.compile(r"[的与和及跟或]+")
_AUTO_BACKUP_DIR_RE = re.compile(r"^(?:pre-restore-|(?:[A-Za-z0-9_.-]+-)?)?((?:19|20)\d{6}T\d{6}Z)-[0-9a-f]{8}$")
_LEGACY_META_LEAD_RE = re.compile(
    r"^(?:source_client|antigravity_conversation_id|thread_id|cwd|updated_at|created_at):\s*\S+"
)

# Curated bidirectional technical & bilingual synonyms (query-side expansion only in Pass 2/3).
_SYNONYM_GROUPS: tuple[tuple[str, ...], ...] = (
    ("配额", "额度", "限流", "quota", "rate limit", "429"),
    ("内存泄漏", "内存泄露", "memory leak", "oom"),
    ("内存占用", "物理内存", "memory usage", "phys_footprint", "ram"),
    ("进程", "进程监控", "process"),
    ("书签", "书签栏", "bookmark", "bookmarks"),
    ("重排", "拖拽排序", "排序", "reorder", "drag"),
    ("持久化", "本地持久化", "persistence", "persistent"),
    ("真实延迟", "节点延迟", "网络抖动", "latency", "jitter"),
    ("录屏", "屏幕录制", "screen recording"),
    ("悬浮工具栏", "工具栏", "floating toolbar", "toolbar"),
    ("多实例", "双实例", "双进程", "multi-instance", "multiple instances"),
    ("双账号", "多账号", "账号隔离", "dual-account", "multi-account"),
    ("钩子", "输出校验钩子", "stop钩子", "hook", "hooks", "stop hook"),
    ("流式", "断流", "流中断", "stream", "streaming", "sse", "disconnected"),
    ("邮箱", "邮件", "mail", "email"),
    ("热重启", "原子重启", "无缝重启", "atomic restart", "kickstart"),
    ("热部署", "容器热部署", "hot reload", "hot deploy"),
    ("上下文压缩", "压缩", "compaction", "compression"),
    ("上下文窗口", "上下文长度", "context window"),
    ("显存", "gpu显存", "vram"),
    ("内存盘", "ramdisk", "tmpfs"),
    ("模拟器", "安卓模拟器", "android emulator", "emulator"),
    ("分辨率", "缩放比例", "resolution", "hidpi", "scaling"),
    ("菜单栏", "状态栏", "menubar", "menu bar", "statusitem"),
    ("特权助手", "提权", "privileged helper", "smjobbless"),
    ("毛玻璃", "液态玻璃", "liquid glass", "vibrancy"),
    ("浅色模式", "深色模式", "外观适配", "light mode", "dark mode", "appearance"),
    ("应用包", "打包", "app bundle", "tauri"),
    ("定时任务", "后台调度", "launchd", "cron", "schedule"),
    ("死链", "断链", "悬空引用", "dangling", "broken link"),
    ("孤岛", "未挂载", "orphan", "unlinked"),
    ("冷记录", "冷数据", "零召回", "cold record", "cold l2"),
    ("归并", "记忆归并", "consolidate", "consolidation"),
    ("扫描", "会话扫描", "增量扫描", "scan"),
    ("重建索引", "全文检索", "索引", "reindex", "fts5"),
    ("备份", "恢复", "快照", "backup", "restore", "snapshot"),
    ("拒记", "隐私过滤", "ignore", "nomem", "opt-out"),
    ("子代理", "多智能体", "蜂群", "subagent", "swarm"),
    ("退避", "超时重试", "回退", "backoff", "fallback", "retry"),
    ("代理网关", "本地代理", "proxy", "gateway"),
    ("上游合并", "冲突预检", "upstream merge", "merge-tree"),
    ("模式迁移", "数据迁移", "schema", "migration"),
    ("剪贴板", "复制粘贴", "clipboard", "pasteboard"),
)


def _build_synonym_map() -> dict[str, tuple[str, ...]]:
    mapping: dict[str, list[str]] = {}
    for group in _SYNONYM_GROUPS:
        norm_group = [item.strip().casefold() for item in group if item.strip()]
        for key in norm_group:
            bucket = mapping.setdefault(key, [])
            for alt in norm_group:
                if alt != key and alt not in bucket:
                    bucket.append(alt)
    return {k: tuple(v) for k, v in mapping.items()}


_SYNONYM_MAP = _build_synonym_map()
_CJK_SYNONYM_KEYS = tuple(sorted((k for k in _SYNONYM_MAP if re.search(r"[\u4e00-\u9fff]", k) and len(k) >= 2), key=len, reverse=True))


def _expand_token_synonyms(term: str) -> list[str]:
    norm = term.strip().casefold()
    if not norm:
        return []
    direct = list(_SYNONYM_MAP.get(norm, ()))
    if direct:
        return direct[:6]
    # Decompose long CJK compounds into sub-synonyms only when fully or substantively matched.
    if re.fullmatch(r"[\u4e00-\u9fff]{4,}", norm):
        found: list[str] = []
        for cjk_key in _CJK_SYNONYM_KEYS:
            if len(cjk_key) >= 2 and cjk_key in norm:
                for alt in _SYNONYM_MAP.get(cjk_key, ()):
                    if alt not in found:
                        found.append(alt)
        return found[:6]
    return []


def _segment_search_tokens(
    tokens: list[str],
) -> tuple[list[str], list[str], list[tuple[list[str], int]], list[str]]:
    """Split CJK/non-CJK boundaries and long CJK compounds for fallback search."""
    seg_long: list[str] = []
    seg_short: list[str] = []
    cjk_compounds: list[tuple[list[str], int]] = []
    snippet_terms: list[str] = []
    for tok in tokens:
        sub = _CJK_BOUNDARY_RE.findall(tok)
        parts = sub if len(sub) > 1 else [tok]
        for part in parts:
            if re.fullmatch(r"[\u4e00-\u9fff]+", part):
                cleaned = [seg for seg in _CJK_CONNECTOR_RE.split(part) if seg] or [part]
                for seg in cleaned:
                    if len(seg) >= 4:
                        bgs = list(dict.fromkeys(seg[i:i + 2] for i in range(len(seg) - 1)))[:24]
                        min_hits = min(len(bgs), max(2, (len(seg) + 1) // 2))
                        cjk_compounds.append((bgs, min_hits))
                        snippet_terms.extend(bgs)
                    elif len(seg) == 3:
                        seg_long.append(seg)
                        snippet_terms.append(seg)
                    else:
                        seg_short.append(seg)
                        snippet_terms.append(seg)
            else:
                if sum(c.isalnum() for c in part) >= 3:
                    seg_long.append(part)
                else:
                    seg_short.append(part)
                snippet_terms.append(part)
    return seg_long, seg_short, cjk_compounds, snippet_terms


def _applicability(value: Any, default: str = "unknown") -> str:
    return value if isinstance(value, str) and value in VALID_APPLICABILITIES else default


def _safe_int(value: Any, fallback: int) -> int:
    if value is None or isinstance(value, bool):
        return fallback
    if isinstance(value, int):
        return value
    s = str(value).strip()
    if not s:
        return fallback
    try:
        return int(s)
    except (TypeError, ValueError):
        return fallback


def _safe_bool_int(value: Any, fallback: int) -> int:
    if isinstance(value, bool):
        return int(value)
    return _safe_int(value, fallback)


def _safe_opt_int(value: Any, fallback: int | None = None) -> int | None:
    if value in (None, "", []) or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    s = str(value).strip()
    if not s:
        return None
    try:
        return int(s)
    except (TypeError, ValueError):
        return fallback


def _split_frontmatter(text: str) -> tuple[str, str] | None:
    """Split YAML frontmatter supporting both LF and CRLF newlines."""
    match = re.match(r"^---\r?\n(.*?)\r?\n---(?:\r?\n|\Z)", text, flags=re.DOTALL)
    if not match:
        return None
    return match.group(1), text[match.end():]


def _task_group_metadata(body: str, record: MemoryRecord) -> None:
    from ..hierarchy import _iter_non_fenced_lines
    for _ls, _le, line in _iter_non_fenced_lines(body):
        match = re.match(r"^[ \t]*(?:[-*+]\s+)?\[(applicability|workspace):\s*([^\]\r\n]*)\][ \t]*$", line, flags=re.IGNORECASE)
        if not match:
            continue
        key, value = match.group(1).lower(), match.group(2).strip()
        if key == "applicability":
            record.applicability = _applicability(value)
        else:
            record.workspace = value


def _replace_section(text: str, heading: str, bullets: list[str]) -> str:
    bounds = section_bounds(text, heading)
    lead = split_rule_blocks(text[bounds[0]:bounds[1]])[0] if bounds else "## " + heading + "\n"
    lead = lead.rstrip("\n") + "\n"
    body = lead + "".join("- " + item.removeprefix("- ").rstrip() + "\n" for item in bullets) + "\n"
    if bounds:
        return text[:bounds[0]] + body + text[bounds[1]:]
    return text.rstrip() + "\n\n" + body if text.strip() else body


def _has_excluded_client_tag(segment: str, excluded_tag: str) -> bool:
    in_backtick = False
    for idx, ch in enumerate(segment):
        if ch == "`":
            in_backtick = not in_backtick
        elif not in_backtick and ch in ("(", "（"):
            match = _TAG_IN_PARENS_RE.match(segment[idx:])
            if match and match.group(1) == excluded_tag:
                return True
    return False


def _split_top_level_items(body: str) -> list[str]:
    items: list[str] = []
    start = 0
    in_backtick = False
    paren_depth = 0
    for idx, ch in enumerate(body):
        if ch == "`":
            in_backtick = not in_backtick
        elif not in_backtick:
            if ch in ("(", "（"):
                paren_depth += 1
            elif ch in (")", "）") and paren_depth > 0:
                paren_depth -= 1
            elif ch == "、" and paren_depth == 0:
                piece = body[start:idx].strip()
                if piece:
                    items.append(piece)
                start = idx + 1
    tail = body[start:].strip()
    if tail:
        items.append(tail)
    return items


def _split_bullet_label(rest: str) -> tuple[str, str] | None:
    in_backtick = False
    paren_depth = 0
    idx = 0
    n = len(rest)
    while idx < n:
        ch = rest[idx]
        if ch == "`":
            in_backtick = not in_backtick
        elif not in_backtick:
            if ch in ("(", "（"):
                paren_depth += 1
            elif ch in (")", "）") and paren_depth > 0:
                paren_depth -= 1
            elif paren_depth == 0:
                if ch == "、":
                    return None
                if ch == "→" or ch == "：" or (ch == "-" and idx + 1 < n and rest[idx + 1] == ">"):
                    end = idx + (2 if ch == "-" else 1)
                    while end < n and rest[end] in (" ", "\t"):
                        end += 1
                    return rest[:end], rest[end:]
                if ch == ":" and rest[idx:idx + 3] != "://":
                    if not re.search(r"#\s*Task\s+Group\s*$", rest[:idx], re.I) and (
                        idx + 1 == n or rest[idx + 1] in (" ", "\t")
                    ):
                        end = idx + 1
                        while end < n and rest[end] in (" ", "\t"):
                            end += 1
                        return rest[:end], rest[end:]
        idx += 1
    return None


def _filter_whats_in_memory(text: str, client: str) -> str:
    excluded_tag = _CLIENT_EXCLUDED_TAG.get(client)
    if not excluded_tag:
        return text
    bounds = section_bounds(text, "What's in Memory")
    if not bounds:
        return text
    section = text[bounds[0]:bounds[1]]
    if excluded_tag not in section:
        return text
    trailing_newlines = section[len(section.rstrip("\n")):]
    in_lines = section.rstrip("\n").splitlines()
    if not in_lines:
        return text

    out: list[str] = [in_lines[0]]
    sub_heading: str | None = None
    sub_lines: list[str] = []
    sub_had_content = False
    sub_kept_content = False
    skip_subsection = False
    dropped_indent: int | None = None

    def _flush_subsection() -> None:
        nonlocal sub_heading, sub_lines, sub_had_content, sub_kept_content, skip_subsection
        if sub_heading is None:
            return
        if not skip_subsection and (sub_kept_content or not sub_had_content):
            while sub_lines and not sub_lines[-1].strip():
                sub_lines.pop()
            if out and out[-1].strip():
                out.append("")
            out.append(sub_heading)
            out.extend(sub_lines)
        sub_heading = None
        sub_lines = []
        sub_had_content = False
        sub_kept_content = False
        skip_subsection = False

    def _emit_line(value: str) -> None:
        target = sub_lines if sub_heading is not None else out
        if not value.strip() and target and not target[-1].strip():
            return
        target.append(value)

    for line in in_lines[1:]:
        if re.match(r"^###\s+", line):
            _flush_subsection()
            dropped_indent = None
            sub_heading = line
            skip_subsection = _has_excluded_client_tag(line, excluded_tag)
            continue
        if skip_subsection:
            continue
        if not line.strip():
            dropped_indent = None
            _emit_line("")
            continue
        lead_indent = len(line) - len(line.lstrip(" \t"))
        if dropped_indent is not None:
            if lead_indent > dropped_indent:
                continue
            dropped_indent = None
        if sub_heading is not None:
            sub_had_content = True
        if excluded_tag not in line:
            _emit_line(line)
            if sub_heading is not None:
                sub_kept_content = True
            continue
        bullet_match = re.match(r"^([ \t]*[-*+][ \t]+)(.*)$", line)
        if bullet_match:
            bullet_prefix, rest = bullet_match.group(1), bullet_match.group(2)
            bullet_indent = len(bullet_prefix) - len(bullet_prefix.lstrip(" \t"))
            label_split = _split_bullet_label(rest)
            if label_split is not None:
                label, items_str = label_split
                if _has_excluded_client_tag(label, excluded_tag):
                    dropped_indent = bullet_indent
                    continue
                emit_prefix = bullet_prefix + label
            else:
                items_str = rest
                emit_prefix = bullet_prefix
            items = _split_top_level_items(items_str)
            kept = [item for item in items if not _has_excluded_client_tag(item, excluded_tag)]
            if kept:
                _emit_line(emit_prefix + "、".join(kept))
                if sub_heading is not None:
                    sub_kept_content = True
            else:
                dropped_indent = bullet_indent
        else:
            items = _split_top_level_items(line)
            kept = [item for item in items if not _has_excluded_client_tag(item, excluded_tag)]
            if kept:
                rewritten = line if len(kept) == len(items) else line[:lead_indent] + "、".join(kept)
                _emit_line(rewritten)
                if sub_heading is not None:
                    sub_kept_content = True

    _flush_subsection()
    while out and not out[-1].strip():
        out.pop()
    filtered_section = "\n".join(out) + trailing_newlines
    return text[:bounds[0]] + filtered_section + text[bounds[1]:]


def _index_backup_stamp(filename: str) -> str | None:
    lead = re.match(r"^((?:19|20)\d{6}T\d{6}Z|\d{12,})[._-]", filename)
    if lead:
        return lead.group(1)
    middle = re.match(r"^.+?\.([^.]+)\.bak(?:\.[^.]+)?$", filename)
    if middle:
        return middle.group(1)
    return None


def _prune_index_backups(backup_dir: Path, *, keep: int = 20) -> list[Path]:
    """Keep only the newest `keep` timestamped backup sets in `index/.backups/`."""
    if keep < 0 or not backup_dir.is_dir():
        return []
    sets: dict[str, list[Path]] = {}
    for entry in backup_dir.iterdir():
        if not entry.is_file():
            continue
        stamp = _index_backup_stamp(entry.name)
        if stamp is None:
            continue
        sets.setdefault(stamp, []).append(entry)
    if len(sets) <= keep:
        return []

    def _stamp_key(item: tuple[str, list[Path]]) -> tuple[int, int, str, int]:
        stamp, paths = item
        try:
            max_mtime = max(p.stat().st_mtime_ns for p in paths)
        except OSError:
            max_mtime = 0
        if stamp.isdigit():
            return (1, int(stamp), stamp, max_mtime)
        return (0, 0, stamp, max_mtime)

    ranked = sorted(sets.items(), key=_stamp_key, reverse=True)
    removed: list[Path] = []
    for _, paths in ranked[keep:]:
        for path in paths:
            try:
                path.unlink(missing_ok=True)
                removed.append(path)
            except OSError:
                pass
    return removed


def _prune_auto_backups(backups_dir: Path, *, keep: int = 10) -> list[Path]:
    """Keep only the newest `keep` auto-generated timestamped / pre-restore backup directories."""
    if keep < 0 or not backups_dir.is_dir():
        return []
    candidates: list[tuple[str, int, Path]] = []
    for entry in backups_dir.iterdir():
        if not entry.is_dir() or entry.is_symlink():
            continue
        match = _AUTO_BACKUP_DIR_RE.match(entry.name)
        if not match:
            continue
        try:
            mtime_ns = entry.stat().st_mtime_ns
        except OSError:
            mtime_ns = 0
        candidates.append((match.group(1), mtime_ns, entry))
    if len(candidates) <= keep:
        return []
    candidates.sort(key=lambda item: (item[0], item[1], item[2].name), reverse=True)
    removed: list[Path] = []
    for _, _, directory in candidates[keep:]:
        try:
            shutil.rmtree(directory)
            removed.append(directory)
        except OSError:
            pass
    return removed


def _parse_filename_iso_timestamp(filename: str) -> int | None:
    """Parse leading UTC ISO date/timestamp from managed note or rollout filenames."""
    name = (filename or "").strip()
    m_full = re.match(
        r"^((?:19|20)\d{2})-(\d{2})-(\d{2})T(\d{2})-(\d{2})-(\d{2})(?:[._-]|$)", name
    )
    if m_full:
        parts = [int(x) for x in m_full.groups()]
        try:
            return int(datetime(parts[0], parts[1], parts[2], parts[3], parts[4], parts[5], tzinfo=timezone.utc).timestamp())
        except ValueError:
            return None
    m_compact = re.match(
        r"^((?:19|20)\d{2})-(\d{2})-(\d{2})T(\d{2})(\d{2})(\d{2})?(?:[._-]|$)", name
    )
    if m_compact:
        y, mo, d, hh, mm = (int(m_compact.group(i)) for i in range(1, 6))
        ss = int(m_compact.group(6) or 0)
        try:
            return int(datetime(y, mo, d, hh, mm, ss, tzinfo=timezone.utc).timestamp())
        except ValueError:
            return None
    m_date = re.match(r"^((?:19|20)\d{2})-(\d{2})-(\d{2})(?:[._-]|$)", name)
    if m_date:
        y, mo, d = (int(m_date.group(i)) for i in range(1, 4))
        try:
            return int(datetime(y, mo, d, 0, 0, 0, tzinfo=timezone.utc).timestamp())
        except ValueError:
            return None
    return None


def _has_unstripped_frontmatter(text: str) -> bool:
    if not text:
        return False
    if _split_frontmatter(text) is not None:
        return True
    return bool(_LEGACY_META_LEAD_RE.match(text))


def _strip_frontmatter_summary(text: str) -> str:
    _, body = _parse_markdown(text)
    cleaned = re.sub(r"^#\s+[^\n]+\n+", "", body, count=1).strip()
    return cleaned or body.strip()


def _parse_markdown_headings(text: str) -> list[dict[str, Any]]:
    """Parse fence-aware Markdown headings with 1-based inclusive section line ranges."""
    lines = text.splitlines()
    total = len(lines)
    raw_headings: list[dict[str, Any]] = []
    fence: str | None = None
    for idx, line in enumerate(lines, 1):
        f_match = re.match(r"^ {0,3}(`{3,}|~{3,})", line)
        if fence is not None:
            if f_match and f_match.group(1)[0] == fence[0] and len(f_match.group(1)) >= len(fence):
                fence = None
            continue
        if f_match:
            fence = f_match.group(1)
            continue
        h_match = re.match(r"^(#{1,6})[ \t]+(.+?)[ \t]*$", line)
        if h_match:
            raw_headings.append({
                "level": len(h_match.group(1)),
                "title": h_match.group(2).strip(),
                "start_line": idx,
                "end_line": total,
            })
    for i, item in enumerate(raw_headings):
        for nxt in raw_headings[i + 1:]:
            if nxt["level"] <= item["level"]:
                item["end_line"] = max(item["start_line"], nxt["start_line"] - 1)
                break
    return raw_headings


def _best_dense_snippet(
    value: str,
    primary_terms: list[str],
    extra_terms: list[str],
) -> tuple[str, int, str | None] | None:
    """Select a <=202-char window maximizing distinct matched query terms with heading context."""
    if not value:
        return None
    lower_val = value.casefold()
    term_specs: list[tuple[str, float, bool]] = []
    seen_terms: set[str] = set()
    for tok in primary_terms:
        low = tok.strip().casefold()
        if low and low not in seen_terms:
            seen_terms.add(low)
            term_specs.append((low, max(2.0, min(8.0, float(len(low)))), True))
    for tok in extra_terms:
        low = tok.strip().casefold()
        if low and low not in seen_terms:
            seen_terms.add(low)
            term_specs.append((low, max(1.0, min(4.0, float(len(low)) * 0.6)), False))
    if not term_specs:
        return None

    occurrences: list[tuple[int, int, int]] = []
    for t_idx, (t_str, _weight, _is_prim) in enumerate(term_specs):
        start_pos = 0
        per_term = 0
        while per_term < 32:
            found = lower_val.find(t_str, start_pos)
            if found < 0:
                break
            occurrences.append((found, t_idx, len(t_str)))
            start_pos = found + max(1, len(t_str))
            per_term += 1
    if not occurrences:
        return None
    occurrences.sort(key=lambda x: (x[0], -x[2]))

    val_len = len(value)
    max_start = max(0, val_len - 200)
    cand_starts: list[int] = []
    seen_starts: set[int] = set()
    for pos, _t_idx, _t_len in occurrences[:80]:
        for lead in (90, 60, 24, 0):
            st = max(0, min(pos - lead, max_start))
            if st not in seen_starts:
                seen_starts.add(st)
                cand_starts.append(st)

    best_key: tuple[int, int, float, int, int] | None = None
    best_start = 0
    best_anchor = occurrences[0][0]
    for st in cand_starts:
        end = st + 200
        in_win = [occ for occ in occurrences if st <= occ[0] and occ[0] + occ[2] <= end + 8]
        if not in_win:
            continue
        uniq_ids = {occ[1] for occ in in_win}
        prim_hits = sum(1 for tid in uniq_ids if term_specs[tid][2])
        weight_sum = sum(term_specs[tid][1] for tid in uniq_ids)
        # Prefer windows covering more distinct query terms, then primary terms & weighted coverage,
        # while preferring lead=90 on ties so surrounding context precedes single-token matches.
        has_lead = 1 if (in_win[0][0] - st) >= 40 or st == 0 else 0
        key = (len(uniq_ids), prim_hits, round(weight_sum, 4), has_lead, -st)
        if best_key is None or key > best_key:
            best_key = key
            best_start = st
            best_anchor = in_win[0][0]

    match_line = value.count("\n", 0, best_anchor) + 1
    headings = _parse_markdown_headings(value)
    enclosing = [
        h for h in headings
        if h["start_line"] <= match_line <= h["end_line"]
    ]
    match_heading: str | None = None
    heading_line = 0
    if enclosing:
        chosen_h = enclosing[-1]
        match_heading = "#" * chosen_h["level"] + " " + chosen_h["title"]
        heading_line = chosen_h["start_line"]

    win_start_line = value.count("\n", 0, best_start) + 1
    if match_heading and heading_line < win_start_line:
        short_h = match_heading if len(match_heading) <= 34 else match_heading[:33] + "…"
        h_prefix = "[" + short_h + "] "
        budget = max(80, 200 - len(h_prefix))
        sub_start = best_start
        if best_anchor + 16 > sub_start + budget:
            sub_start = max(0, min(best_anchor - budget // 3, max(0, val_len - budget)))
        body_slice = (
            ("…" if sub_start else "")
            + value[sub_start : sub_start + budget]
            + ("…" if sub_start + budget < val_len else "")
        )
        snippet = h_prefix + body_slice
    else:
        snippet = (
            ("…" if best_start else "")
            + value[best_start : best_start + 200]
            + ("…" if best_start + 200 < val_len else "")
        )
    return snippet, match_line, match_heading


def _parse_markdown(text: str) -> tuple[dict[str, Any], str]:
    meta: dict[str, Any] = {}
    body = text
    fm = _split_frontmatter(text)
    if fm is not None:
        head, body = fm
        pending_list = ""
        def scalar(value: str) -> Any:
            value = value.strip()
            try:
                return json.loads(value)
            except (ValueError, TypeError):
                if value.startswith("[") and value.endswith("]"):
                    return [scalar(part) for part in value[1:-1].split(",") if part.strip()]
                if value.startswith("'") and value.endswith("'"):
                    return value[1:-1].replace("''", "'")
                return value
        for line in head.splitlines():
            item = re.match(r"^\s+-\s+(.*)$", line)
            if item and pending_list:
                meta[pending_list].append(scalar(item.group(1)))
                continue
            key, sep, value = line.partition(":")
            if not sep:
                continue
            key, value = key.strip(), value.strip()
            if not value:
                meta[key], pending_list = [], key
            else:
                meta[key], pending_list = scalar(value), ""
        body = body.lstrip("\r\n")
    else:
        lines = text.splitlines(keepends=True)
        count = 0
        for line in lines:
            match = re.match(r"^([A-Za-z_][A-Za-z0-9_]*):\s*(.*?)\s*$", line)
            if not match:
                break
            meta[match.group(1)] = match.group(2)
            count += 1
        if count and count < len(lines) and not lines[count].strip():
            body = "".join(lines[count + 1:]).lstrip("\r\n")
    return meta, body


def _get_task_group_meta(meta: dict[str, Any]) -> Any:
    if "trimemory_task_groups" in meta:
        return meta["trimemory_task_groups"]
    return meta.get("agent_memory_task_groups", {})


def _preserve_group_status(old: str, new: str) -> str:
    old_meta, _ = _parse_markdown(old)
    new_meta, _ = _parse_markdown(new)
    has_old = "trimemory_task_groups" in old_meta or "agent_memory_task_groups" in old_meta
    has_new = "trimemory_task_groups" in new_meta or "agent_memory_task_groups" in new_meta
    if not has_old or has_new:
        return new
    line = "trimemory_task_groups: " + json.dumps(_get_task_group_meta(old_meta), ensure_ascii=False)
    fm = _split_frontmatter(new)
    if fm is not None:
        head, body = fm
        head_clean = head.rstrip("\r\n")
        return "---\n" + (head_clean + "\n" if head_clean else "") + line + "\n---\n\n" + body.lstrip("\r\n")
    return "---\n" + line + "\n---\n\n" + new


def _upsert_sql(conn: sqlite3.Connection, record: MemoryRecord) -> None:
    values = [json.dumps(record.tags, ensure_ascii=False) if name == "tags" else getattr(record, name)
              for name in _COLUMNS]
    updates = ",".join(name + "=excluded." + name for name in _COLUMNS if name != "id")
    conn.execute("INSERT INTO memories(" + ",".join(_COLUMNS) + ") VALUES(" + ",".join("?" for _ in _COLUMNS) +
                 ") ON CONFLICT(id) DO UPDATE SET " + updates, values)


def _upgrade_applicability_default(conn: sqlite3.Connection) -> None:
    # SQLite cannot alter a column default in place; rebuild while retaining indexes and FTS triggers.
    columns = list(conn.execute("PRAGMA table_info(memories)"))
    column = next(item for item in columns if item["name"] == "applicability")
    if str(column["dflt_value"] or "").strip("'\"").lower() != "universal":
        return
    schema = conn.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='memories'").fetchone()[0]
    updated = re.sub(r"""(?i)(\bapplicability\b\s+TEXT\b[^,]*?\bDEFAULT\s+)(?:'universal'|"universal")""",
                     lambda match: match.group(1) + "'unknown'", schema, count=1)
    if updated == schema:
        raise ValueError("cannot upgrade memories applicability default")
    temp = "memories_upgrade_" + uuid.uuid4().hex
    create = re.sub(r'(?i)^CREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?(?:"memories"|\[memories\]|\x60memories\x60|memories)',
                    'CREATE TABLE "' + temp + '"', updated, count=1)
    if create == updated:
        raise ValueError("cannot upgrade memories table schema")
    objects = [row[0] for row in conn.execute(
        "SELECT sql FROM sqlite_master WHERE tbl_name='memories' AND type IN ('index','trigger') AND sql IS NOT NULL")]
    names = ",".join('"' + item["name"].replace('"', '""') + '"' for item in columns)
    conn.execute("SAVEPOINT applicability_default_upgrade")
    try:
        conn.execute(create)
        conn.execute('INSERT INTO "' + temp + '" (' + names + ') SELECT ' + names + ' FROM memories')
        conn.execute("DROP TABLE memories")
        conn.execute('ALTER TABLE "' + temp + '" RENAME TO memories')
        for sql in objects:
            conn.execute(sql)
        conn.execute("RELEASE applicability_default_upgrade")
    except Exception:
        conn.execute("ROLLBACK TO applicability_default_upgrade")
        conn.execute("RELEASE applicability_default_upgrade")
        raise


class StorageEngine:
    def __init__(self, memory_home: str | Path | None = None, *, read_only: bool = False):
        self.memory_home = resolve_memory_home(memory_home)
        self.db_path = self.memory_home / "storage" / "memory.sqlite"
        self._state = StateManager(self.memory_home, read_only=read_only)
        self._read_only = False
        if read_only and self._db_ready_for_readonly():
            self._read_only = True
            return
        with self._state.lock("storage", timeout=30):
            self.ensure_layout()
            self._init_db()

    def _db_ready_for_readonly(self) -> bool:
        try:
            try:
                st = os.stat(self.db_path)
            except FileNotFoundError:
                try:
                    os.stat(self.memory_home)
                except FileNotFoundError:
                    return False
                return False
            if not stat.S_ISREG(st.st_mode) or st.st_size <= 0:
                return False
            with self.db_path.open("rb"):
                pass
            uri = "file:" + pathname2url(str(self.db_path)) + "?mode=ro"
            with contextlib.closing(sqlite3.connect(uri, uri=True, timeout=5.0)) as conn:
                conn.row_factory = sqlite3.Row
                tables = {
                    row["name"]
                    for row in conn.execute(
                        "SELECT name FROM sqlite_master WHERE type IN ('table', 'virtual table')"
                    ).fetchall()
                }
                if not {"memories", "pending_consolidations", "memories_fts"}.issubset(tables):
                    return False
                cols = list(conn.execute("PRAGMA table_info(memories)").fetchall())
                col_names = {row["name"] for row in cols}
                if not {"applicability", "source_sha256", "transcript_path"}.issubset(col_names):
                    return False
                app_col = next((row for row in cols if row["name"] == "applicability"), None)
                if app_col is None or str(app_col["dflt_value"] or "").strip("'\"").lower() == "universal":
                    return False
                trig_rows = {
                    row["name"]: re.sub(r"\s+", "", (row["sql"] or "").lower())
                    for row in conn.execute(
                        "SELECT name, sql FROM sqlite_master WHERE type='trigger' AND name IN ('memories_ai', 'memories_au')"
                    ).fetchall()
                }
                if (
                    _FTS_LEGACY_TRIGGER_SIG not in trig_rows.get("memories_ai", "")
                    or _FTS_LEGACY_TRIGGER_SIG not in trig_rows.get("memories_au", "")
                ):
                    return False
            return True
        except PermissionError:
            raise
        except (OSError, sqlite3.Error):
            return False

    def ensure_layout(self) -> None:
        for name in ("index", "knowledge_base", "rollouts", "notes", "runbooks", "storage", "sync/logs",
                     "archive/superseded", "archive/test_responses", "archive/scratch", "archive/governance",
                     "archive/duplicates", "archive/retired_skills"):
            (self.memory_home / name).mkdir(parents=True, exist_ok=True)
        links = {
            "rollout_summaries": "rollouts", "skills": "runbooks", "MEMORY.md": "knowledge_base/memory.md",
            "index/rollout_summaries": "../rollouts", "index/skills": "../runbooks",
            "index/MEMORY.md": "../knowledge_base/memory.md",
            "knowledge_base/rollout_summaries": "../rollouts", "knowledge_base/skills": "../runbooks",
        }
        for name, target in links.items():
            path = self.memory_home / name
            if not path.exists() and not path.is_symlink():
                path.symlink_to(target)

    def ensure_seed_files(self) -> None:
        for path, content in ((self.memory_home / "index/memory_summary.md",
                               "## User preferences\n\n## General Tips\n\n## What's in Memory\n"),
                              (self.memory_home / "knowledge_base/memory.md", "# Memory\n")):
            if not path.exists():
                try:
                    with path.open("x", encoding="utf-8") as handle:
                        handle.write(content)
                except FileExistsError:
                    pass

    @contextlib.contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(str(self.db_path), timeout=10)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA synchronous=NORMAL")
            yield conn
        finally:
            conn.close()

    def _init_db(self) -> None:
        with self._connect() as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.executescript("""
                CREATE TABLE IF NOT EXISTS memories (
                  id TEXT PRIMARY KEY, source_agent TEXT NOT NULL DEFAULT 'agy', slug TEXT NOT NULL,
                  category TEXT NOT NULL, title TEXT NOT NULL, workspace TEXT NOT NULL DEFAULT '',
                  tags TEXT NOT NULL DEFAULT '[]', summary TEXT NOT NULL, raw_memory TEXT NOT NULL DEFAULT '',
                  source_file TEXT, created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL,
                  consolidated_at INTEGER, recall_count INTEGER NOT NULL DEFAULT 0, last_recalled_at INTEGER,
                  valid_from INTEGER NOT NULL, valid_to INTEGER, is_active INTEGER NOT NULL DEFAULT 1,
                  clean_status TEXT NOT NULL DEFAULT 'active',
                  applicability TEXT NOT NULL DEFAULT 'unknown', source_sha256 TEXT NOT NULL DEFAULT '',
                  transcript_path TEXT NOT NULL DEFAULT ''
                );
                CREATE TABLE IF NOT EXISTS pending_consolidations (
                  id TEXT PRIMARY KEY, superseded_ids TEXT NOT NULL, sync_required INTEGER NOT NULL
                );
                CREATE VIRTUAL TABLE IF NOT EXISTS memories_fts USING fts5(
                  id UNINDEXED, slug, title, tags, workspace, summary, raw_memory, tokenize='trigram'
                );
                CREATE TRIGGER IF NOT EXISTS memories_ai AFTER INSERT ON memories
                WHEN new.is_active=1 AND new.clean_status='active' BEGIN
                  INSERT INTO memories_fts(id,slug,title,tags,workspace,summary,raw_memory)
                  VALUES(new.id,new.slug,new.title,new.tags,new.workspace,new.summary,
                         CASE WHEN substr(ltrim(new.raw_memory), 1, 1) = '{' THEN '' ELSE new.raw_memory END);
                END;
                CREATE TRIGGER IF NOT EXISTS memories_au AFTER UPDATE ON memories BEGIN
                  DELETE FROM memories_fts WHERE id=old.id;
                  INSERT INTO memories_fts(id,slug,title,tags,workspace,summary,raw_memory)
                  SELECT new.id,new.slug,new.title,new.tags,new.workspace,new.summary,
                         CASE WHEN substr(ltrim(new.raw_memory), 1, 1) = '{' THEN '' ELSE new.raw_memory END
                  WHERE new.is_active=1 AND new.clean_status='active';
                END;
                CREATE TRIGGER IF NOT EXISTS memories_ad AFTER DELETE ON memories BEGIN
                  DELETE FROM memories_fts WHERE id=old.id;
                END;
            """)
            columns = {row["name"] for row in conn.execute("PRAGMA table_info(memories)")}
            if "applicability" not in columns:
                conn.execute("ALTER TABLE memories ADD COLUMN applicability TEXT NOT NULL DEFAULT 'unknown'")
            if "source_sha256" not in columns:
                conn.execute("ALTER TABLE memories ADD COLUMN source_sha256 TEXT NOT NULL DEFAULT ''")
            if "transcript_path" not in columns:
                conn.execute("ALTER TABLE memories ADD COLUMN transcript_path TEXT NOT NULL DEFAULT ''")
            _upgrade_applicability_default(conn)
            trig_rows = {
                row["name"]: re.sub(r"\s+", "", (row["sql"] or "").lower())
                for row in conn.execute(
                    "SELECT name, sql FROM sqlite_master WHERE type='trigger' AND name IN ('memories_ai', 'memories_au')"
                ).fetchall()
            }
            if (
                _FTS_LEGACY_TRIGGER_SIG not in trig_rows.get("memories_ai", "")
                or _FTS_LEGACY_TRIGGER_SIG not in trig_rows.get("memories_au", "")
            ):
                conn.execute("DROP TRIGGER IF EXISTS memories_ai")
                conn.execute("DROP TRIGGER IF EXISTS memories_au")
                conn.execute(_CREATE_MEMORIES_AI_SQL)
                conn.execute(_CREATE_MEMORIES_AU_SQL)
                conn.execute("DELETE FROM memories_fts")
                conn.execute(
                    "INSERT INTO memories_fts(id,slug,title,tags,workspace,summary,raw_memory) "
                    "SELECT id,slug,title,tags,workspace,summary,"
                    "CASE WHEN substr(ltrim(raw_memory), 1, 1) = '{' THEN '' ELSE raw_memory END "
                    "FROM memories WHERE is_active=1 AND clean_status='active'"
                )
                conn.execute("INSERT INTO memories_fts(memories_fts) VALUES('rebuild')")
                conn.execute("INSERT INTO memories_fts(memories_fts) VALUES('optimize')")
            invalid_app = "applicability IS NULL OR applicability NOT IN ('universal','agy_only','codex_only','unknown')"
            if conn.execute("SELECT 1 FROM memories WHERE " + invalid_app + " LIMIT 1").fetchone():
                conn.execute("UPDATE memories SET applicability='unknown' WHERE " + invalid_app)
            for row in conn.execute("SELECT id,source_file,consolidated_at FROM memories WHERE source_sha256='' AND consolidated_at IS NOT NULL AND source_file IS NOT NULL").fetchall():
                path = self._managed_path(row["source_file"])
                if path and path.is_file() and int(path.stat().st_mtime) <= int(row["consolidated_at"]) + 1:
                    conn.execute("UPDATE memories SET source_sha256=? WHERE id=?", (hashlib.sha256(path.read_bytes()).hexdigest(), row["id"]))
            candidates = conn.execute(
                "SELECT id, source_file FROM memories WHERE transcript_path='' AND category IN ('rollout', 'note')"
            ).fetchall()
            if candidates:
                try:
                    sessions = self._state.list_sessions()
                except Exception:
                    sessions = []
                sessions = [entry for entry in sessions if not entry.get("ignored") and session_source_path(entry)]
                updates: list[tuple[str, str]] = []
                for row in candidates:
                    entry = resolve_record_session(dict(row), sessions, self.memory_home)
                    if entry:
                        updates.append((session_source_path(entry), row["id"]))
                if updates:
                    conn.executemany(
                        "UPDATE memories SET transcript_path=? WHERE id=? AND transcript_path=''", updates,
                    )
            conn.commit()

    def _row(self, row: sqlite3.Row) -> MemoryRecord:
        values = dict(row)
        values["tags"] = json.loads(values.get("tags") or "[]")
        values["applicability"] = _applicability(values.get("applicability"))
        if "score" in values:
            values["score"] = float(values["score"] or 0)
        return MemoryRecord(**{key: value for key, value in values.items() if key in MemoryRecord.__dataclass_fields__})

    def _path(self, source_file: str | None) -> Path | None:
        if not source_file:
            return None
        path = Path(source_file)
        return path if path.is_absolute() else self.memory_home / path

    def _managed_path(self, source_file: str | None) -> Path | None:
        path = self._path(source_file)
        if path is None or path.suffix.lower() != ".md":
            return None
        if path.name == "SKILL.md" and (path.is_symlink() or path.parent.is_symlink()):
            return None
        resolved = path.resolve()
        if any(resolved.parent == (self.memory_home / name).resolve() for name in ("rollouts", "notes")):
            return resolved
        if resolved.name == "SKILL.md" and resolved.parent.parent == (self.memory_home / "runbooks").resolve():
            return resolved
        return None

    @staticmethod
    def _markdown(record: MemoryRecord, preserved_meta: dict[str, Any] | None = None) -> str:
        fields: dict[str, Any] = dict(preserved_meta or {})
        fields.pop("source_sha256", None)
        if not record.raw_memory:
            fields.pop("raw_memory", None)
        if not record.transcript_path:
            fields.pop("transcript_path", None)
        fields.update({
            name: getattr(record, name)
            for name in _COLUMNS
            if name not in ("summary", "source_sha256")
            and not (name == "raw_memory" and not getattr(record, name))
            and not (name == "transcript_path" and not getattr(record, name))
        })
        return "---\n" + "".join(key + ": " + json.dumps(value, ensure_ascii=False) + "\n"
                                 for key, value in fields.items()) + "---\n\n# " + record.title + "\n\n" + record.summary.strip() + "\n"

    def upsert_record(self, record: MemoryRecord, *, write_markdown: bool = True,
                      mark_consolidated: bool = False, preserve_consolidated: bool = False) -> MemoryRecord:
        with self._state.lock("storage", timeout=30):
            with self._connect() as conn:
                existing_row = conn.execute("SELECT * FROM memories WHERE id=?", (record.id,)).fetchone()
            existing = self._row(existing_row) if existing_row else None
            now = int(time.time())
            recall_count = record.recall_count
            last_recalled_at = record.last_recalled_at
            if existing:
                recall_count = max(int(existing.recall_count or 0), int(record.recall_count or 0))
                if existing.last_recalled_at is not None and (
                    last_recalled_at is None or existing.last_recalled_at > last_recalled_at
                ):
                    last_recalled_at = existing.last_recalled_at
            record = replace(
                record,
                created_at=record.created_at or (existing.created_at if existing else now),
                updated_at=record.updated_at or now,
                valid_from=record.valid_from or (existing.valid_from if existing and existing.valid_from else now),
                recall_count=recall_count,
                last_recalled_at=last_recalled_at,
                applicability=_applicability(record.applicability),
            )
            if record.is_active == 1 and record.clean_status == "active":
                record.valid_to = None
            if mark_consolidated:
                record.consolidated_at = record.updated_at
            elif not preserve_consolidated:
                record.consolidated_at = None
            if existing and not record.source_file:
                record.source_file = existing.source_file
            if existing and not record.transcript_path:
                record.transcript_path = existing.transcript_path
            old_path = self._managed_path(existing.source_file) if existing else None
            path = None
            previous_bytes = None
            if write_markdown and record.category in _MANAGED:
                slug = re.sub(r"[^\w.-]+", "-", record.slug, flags=re.UNICODE).strip(".-") or "memory"
                if record.category == "runbook":
                    root = (self.memory_home / "runbooks").resolve()
                    path = old_path if old_path and old_path.name == "SKILL.md" and old_path.parent.parent == root else None
                    if path is None:
                        slug = slug[:80].strip(".-") or "memory"
                        path = root / slug / "SKILL.md"
                        if path.parent.is_symlink() or path.is_symlink() or path.resolve().parent.parent != root:
                            raise ValueError("runbook path escapes the runbooks directory")
                        if path.exists():
                            slug = slug[:70] + "-" + uuid.uuid5(uuid.NAMESPACE_URL, record.id).hex[:8]
                            path = root / slug / "SKILL.md"
                        if path.parent.is_symlink() or path.is_symlink() or path.resolve().parent.parent != root:
                            raise ValueError("runbook path escapes the runbooks directory")
                        if path.exists():
                            raise ValueError("runbook path is already occupied")
                else:
                    directory = self.memory_home / ("rollouts" if record.category == "rollout" else "notes")
                    path = self._managed_path(record.source_file)
                    if path is None or path.parent != directory.resolve():
                        filename = datetime.fromtimestamp(record.created_at, timezone.utc).strftime("%Y-%m-%dT%H-%M-%S")
                        path = directory / (filename + "-" + slug[:80] + "-" + uuid.uuid5(uuid.NAMESPACE_URL, record.id).hex[:8] + ".md")
                record.source_file = str(path.relative_to(self.memory_home))
                previous_bytes = path.read_bytes() if path.exists() else None
                preserved_meta = _parse_markdown(previous_bytes.decode("utf-8"))[0] if previous_bytes else None
                markdown = self._markdown(record, preserved_meta)
                _atomic_text(path, markdown)
                record.source_sha256 = hashlib.sha256(markdown.encode("utf-8")).hexdigest()
            try:
                with self._connect() as conn:
                    _upsert_sql(conn, record)
                    conn.commit()
            except Exception:
                if path:
                    if previous_bytes is None:
                        path.unlink(missing_ok=True)
                    else:
                        _atomic_text(path, previous_bytes.decode("utf-8"))
                raise
            if old_path and path and old_path != path:
                old_path.unlink(missing_ok=True)
            return record

    def get_record(self, id_or_slug: str, *, bump_recall: bool = False) -> MemoryRecord | None:
        lock = self._state.lock("storage", timeout=30) if bump_recall else contextlib.nullcontext()
        with lock, self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM memories WHERE id=? OR slug=? ORDER BY id=? DESC, is_active DESC, updated_at DESC, id LIMIT 1",
                (id_or_slug, id_or_slug, id_or_slug),
            ).fetchone()
            if not row:
                return None
            if bump_recall:
                conn.execute("UPDATE memories SET recall_count=recall_count+1,last_recalled_at=? WHERE id=?",
                             (int(time.time()), row["id"]))
                conn.commit()
                row = conn.execute("SELECT * FROM memories WHERE id=?", (row["id"],)).fetchone()
            return self._row(row)

    def record_file_recalls(self, rel_files: list[str], *, recalled_at: int | None = None) -> int:
        candidates: list[str] = []
        seen: set[str] = set()
        for raw in rel_files:
            canon = self._canon_rel_file(raw)
            if not canon:
                continue
            for item in (canon,):
                if item not in seen:
                    seen.add(item)
                    candidates.append(item)
            if canon.startswith("runbooks/"):
                alias = "skills/" + canon[len("runbooks/"):]
                if alias not in seen:
                    seen.add(alias)
                    candidates.append(alias)
            elif canon.startswith("rollouts/"):
                alias = "rollout_summaries/" + canon[len("rollouts/"):]
                if alias not in seen:
                    seen.add(alias)
                    candidates.append(alias)
        if not candidates:
            return 0
        ts = int(time.time()) if recalled_at is None else int(recalled_at)
        placeholders = ",".join("?" for _ in candidates)
        with self._state.lock("storage", timeout=30), self._connect() as conn:
            cursor = conn.execute(
                "UPDATE memories SET recall_count=recall_count+1, "
                "last_recalled_at=CASE WHEN last_recalled_at IS NULL OR last_recalled_at<? THEN ? ELSE last_recalled_at END "
                "WHERE is_active=1 AND clean_status='active' AND source_file IN (" + placeholders + ")",
                [ts, ts, *candidates],
            )
            conn.commit()
            return cursor.rowcount

    def list_records(self, *, source_agent: str = "", category: str = "", workspace: str = "",
                     status: str = "active", limit: int = 100, offset: int = 0,
                     for_agent: str = "", applicability: str = "") -> list[MemoryRecord]:
        if status not in ("active", "archived", "all"):
            raise ValueError("invalid status")
        if for_agent not in ("", "agy", "codex", "shared"):
            raise ValueError("invalid agent view")
        where = []
        args: list[Any] = []
        if status == "active":
            where.append("is_active=1 AND clean_status='active'")
        elif status == "archived":
            where.append("(is_active!=1 OR clean_status!='active')")
        for col, val in (("source_agent", source_agent), ("category", category), ("workspace", workspace),
                         ("applicability", applicability)):
            if val:
                where.append(col + "=?")
                args.append(val)
        if for_agent == "shared":
            where.append("applicability NOT IN ('agy_only', 'codex_only')")
        elif for_agent:
            where.append("applicability!=?")
            args.append("codex_only" if for_agent == "agy" else "agy_only")
        sql = "SELECT * FROM memories" + (" WHERE " + " AND ".join(where) if where else "")
        sql += " ORDER BY updated_at DESC,id LIMIT ? OFFSET ?"
        with self._connect() as conn:
            return [self._row(row) for row in conn.execute(sql, [*args, max(0, limit), max(0, offset)])]

    def format_record_view(
        self,
        record: MemoryRecord,
        *,
        raw: bool = False,
        outline: bool = False,
        section: str | None = None,
        lines: str | None = None,
        around: str | None = None,
        context_lines: int = 5,
    ) -> dict[str, Any]:
        """Format a non-mutating record dictionary with duplicate raw_memory folding and local slices."""
        data = record.to_dict()
        prose_raw = "" if record.raw_memory.lstrip().startswith("{") else record.raw_memory
        body_text = record.summary if record.summary else prose_raw
        all_lines = body_text.splitlines()
        total_lines = len(all_lines)
        data["body_chars"] = len(body_text)
        data["body_lines"] = total_lines

        if not raw and record.raw_memory.lstrip().startswith("{"):
            try:
                parsed_raw = json.loads(record.raw_memory)
            except (TypeError, ValueError):
                parsed_raw = None
            if isinstance(parsed_raw, dict) and "rollout_summary" in parsed_raw:
                raw_sum = str(parsed_raw.get("rollout_summary") or "").strip()
                if raw_sum and record.summary.strip() and raw_sum == record.summary.strip():
                    compact_raw = dict(parsed_raw)
                    compact_raw.pop("rollout_summary", None)
                    compact_raw["rollout_summary_omitted"] = True
                    data["raw_memory"] = json.dumps(compact_raw, ensure_ascii=False)
                    data["raw_memory_deduped"] = True

        headings = _parse_markdown_headings(body_text)
        if outline:
            data["headings"] = headings

        slice_requested = bool(
            (section and section.strip())
            or (lines and lines.strip())
            or (around and around.strip())
        )
        if outline and not slice_requested:
            data["view_mode"] = "outline"
            data["summary"] = ""
            if not raw:
                data["raw_memory"] = ""
            return data

        if section and section.strip():
            needle = section.strip().lstrip("#").strip().casefold()
            exact = [h for h in headings if h["title"].casefold() == needle]
            partial = exact or [h for h in headings if needle in h["title"].casefold()]
            data["view_mode"] = "section"
            if partial:
                chosen = partial[0]
                s_line, e_line = chosen["start_line"], chosen["end_line"]
                sliced = "\n".join(all_lines[s_line - 1 : e_line])
                data["matched_section"] = chosen
                data["start_line"] = s_line
                data["end_line"] = e_line
                data["slice"] = sliced
                data["summary"] = sliced
            else:
                data["matched_section"] = None
                data["slice"] = ""
                data["summary"] = ""
                data.setdefault("headings", headings)
            if not raw:
                data["raw_memory"] = ""
            return data

        if lines and lines.strip():
            m_range = re.fullmatch(r"\s*(\d+)(?:\s*[:-]\s*(\d+))?\s*", lines)
            if not m_range:
                raise ValueError("invalid line range: " + str(lines))
            s_line = int(m_range.group(1))
            e_line = int(m_range.group(2) or s_line)
            if s_line < 1 or e_line < s_line:
                raise ValueError("invalid line range: " + str(lines))
            eff_end = min(e_line, total_lines) if total_lines > 0 else 0
            sliced = "\n".join(all_lines[s_line - 1 : eff_end]) if total_lines >= s_line else ""
            data["view_mode"] = "lines"
            data["start_line"] = s_line
            data["end_line"] = eff_end
            data["slice"] = sliced
            data["summary"] = sliced
            if not raw:
                data["raw_memory"] = ""
            return data

        if around and around.strip():
            ctx = max(0, int(context_lines))
            q_raw = around.strip().casefold()
            q_tokens = [t.casefold() for t in re.findall(r"\S+", around) if t.strip()]
            hit_lines: list[int] = []
            for ln, text_line in enumerate(all_lines, 1):
                low_line = text_line.casefold()
                if q_raw in low_line or (q_tokens and all(tok in low_line for tok in q_tokens)):
                    hit_lines.append(ln)
            if not hit_lines and q_tokens:
                for ln, text_line in enumerate(all_lines, 1):
                    low_line = text_line.casefold()
                    if any(tok in low_line for tok in q_tokens):
                        hit_lines.append(ln)
            windows: list[list[int]] = []
            for ln in hit_lines[:20]:
                w_s = max(1, ln - ctx)
                w_e = min(total_lines, ln + ctx)
                if windows and w_s <= windows[-1][1] + 1:
                    windows[-1][1] = max(windows[-1][1], w_e)
                else:
                    windows.append([w_s, w_e, ln])
            chunks: list[dict[str, Any]] = []
            rendered_parts: list[str] = []
            for w_s, w_e, anchor_ln in windows:
                enc = [h for h in headings if h["start_line"] <= anchor_ln <= h["end_line"]]
                h_label = ("#" * enc[-1]["level"] + " " + enc[-1]["title"]) if enc else None
                chunk_text = "\n".join(all_lines[w_s - 1 : w_e])
                chunks.append({
                    "start_line": w_s,
                    "end_line": w_e,
                    "heading": h_label,
                    "text": chunk_text,
                })
                rendered_parts.append(chunk_text)
            sliced = "\n...\n".join(rendered_parts)
            data["view_mode"] = "around"
            data["matches"] = chunks
            if windows:
                data["start_line"] = windows[0][0]
                data["end_line"] = windows[-1][1]
            data["slice"] = sliced
            data["summary"] = sliced
            if not raw:
                data["raw_memory"] = ""
            return data

        return data

    def search(self, query: str, *, source_agent: str = "", category: str = "", workspace: str = "",
               include_inactive: bool = False, limit: int = 10, for_agent: str = "",
               applicability: str = "") -> list[MemoryRecord]:
        if for_agent not in ("", "agy", "codex", "shared"):
            raise ValueError("invalid agent view")
        tokens = re.findall(r"\S+", query)
        if not tokens or limit <= 0:
            return []
        long = [token for token in tokens if sum(c.isalnum() for c in token) >= 3]
        short = [token for token in tokens if token not in long]
        raw_prose_sql = "(CASE WHEN substr(ltrim(m.raw_memory),1,1)='{' THEN '' ELSE m.raw_memory END)"
        column = "(m.title||' '||m.slug||' '||m.tags||' '||m.workspace||' '||m.summary||' '||" + raw_prose_sql + ")"
        like = lambda token: "%" + token.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
        # Affinity is a ranking hint, not a workspace filter. Path separators prevent prefix collisions.
        ws = workspace.rstrip("/") or ("/" if workspace else "")
        affinity = ("CASE WHEN ?!='' AND m.workspace!='' AND (rtrim(m.workspace,'/')=rtrim(?,'/') "
                    "OR substr(rtrim(m.workspace,'/')||'/',1,length(rtrim(?,'/')||'/'))=rtrim(?,'/')||'/' "
                    "OR substr(rtrim(?,'/')||'/',1,length(rtrim(m.workspace,'/')||'/'))=rtrim(m.workspace,'/')||'/') "
                    "THEN 1.5 ELSE 1.0 END")
        recall_boost = (" * (CASE WHEN m.recall_count>=10 THEN 1.15 WHEN m.recall_count>=3 THEN 1.08 "
                        "WHEN m.recall_count>=1 THEN 1.03 ELSE 1.0 END)")

        def _base_filters(conditions: list[str], args: list[Any]) -> None:
            if not include_inactive:
                conditions.append("m.is_active=1 AND m.clean_status='active'")
            for col, val in (("source_agent", source_agent), ("category", category), ("applicability", applicability)):
                if val:
                    conditions.append("m." + col + "=?")
                    args.append(val)
            if for_agent == "shared":
                conditions.append("m.applicability NOT IN ('agy_only', 'codex_only')")
            elif for_agent:
                conditions.append("m.applicability!=?")
                args.append("codex_only" if for_agent == "agy" else "agy_only")

        def _term_field_score_sql(score_args_out: list[Any], term: str) -> str:
            lk = like(term)
            score_args_out.extend((lk, lk, lk, lk))
            return (
                "((CASE WHEN m.title LIKE ? ESCAPE '\\' THEN 8.0 ELSE 0.0 END)"
                " + (CASE WHEN m.slug LIKE ? ESCAPE '\\' THEN 6.0 ELSE 0.0 END)"
                " + (CASE WHEN (m.summary||' '||m.tags||' '||m.workspace) LIKE ? ESCAPE '\\' THEN 2.0 ELSE 0.0 END)"
                " + (CASE WHEN " + raw_prose_sql + " LIKE ? ESCAPE '\\' THEN 1.0 ELSE 0.0 END))"
            )

        def _run_query(
            long_terms: list[str],
            short_terms: list[str],
            compounds: list[tuple[list[str], int]],
            fts_expr: str,
            penalty: float = 1.0,
            inactive_or: bool = False,
        ) -> list[sqlite3.Row]:
            conditions: list[str] = []
            args: list[Any] = []
            join = ""
            join_args: list[Any] = []
            if long_terms:
                # Schema columns: id (UNINDEXED), slug, title, tags, workspace, summary, raw_memory.
                join = (" LEFT JOIN (SELECT id, bm25(memories_fts, 0.0, 6.0, 8.0, 2.0, 1.5, 4.0, 1.0) AS rank "
                        "FROM memories_fts WHERE memories_fts MATCH ?) f ON f.id=m.id")
                join_args.append(fts_expr)
                if include_inactive:
                    inactive_op = " OR " if inactive_or else " AND "
                    inactive = inactive_op.join(column + " LIKE ? ESCAPE '\\'" for _ in long_terms)
                    conditions.append("(f.id IS NOT NULL OR "
                                      "((m.is_active!=1 OR m.clean_status!='active') AND (" + inactive + ")))")
                    args.extend(like(t) for t in long_terms)
                else:
                    conditions.append("f.id IS NOT NULL")
            for token in short_terms:
                conditions.append(column + " LIKE ? ESCAPE '\\'")
                args.append(like(token))
            compound_expr = ""
            compound_score_args: list[Any] = []
            for bgs, min_hits in compounds:
                hit_sum = "(" + " + ".join(f"(CASE WHEN {column} LIKE ? ESCAPE '\\' THEN 1 ELSE 0 END)" for _ in bgs) + ")"
                conditions.append(f"{hit_sum} >= ?")
                like_bgs = [like(bg) for bg in bgs]
                args.extend(like_bgs)
                args.append(min_hits)
                # Weight each matched bigram by field importance: title(8) / slug(6) / summary(2) / raw_memory(1).
                weighted_sum = "(" + " + ".join(_term_field_score_sql(compound_score_args, bg) for bg in bgs) + ")"
                compound_expr += f" * (({weighted_sum}) / {8.0 * len(bgs)})"
            _base_filters(conditions, args)
            if long_terms:
                relevance = (" * (CASE WHEN f.rank IS NULL THEN 1e-9 ELSE MAX(-f.rank, 1e-12) END)"
                             + (" * ?" if penalty < 1.0 else ""))
            else:
                relevance = " * ?" if penalty < 1.0 else ""
            score_args: list[Any] = [ws, ws, ws, ws, ws, *([penalty] if penalty < 1.0 else []), *compound_score_args]
            sql = ("SELECT m.*, (" + affinity + ")" + recall_boost + relevance + compound_expr +
                   " AS score FROM memories m" + join + " WHERE " + " AND ".join(conditions) +
                   " ORDER BY score DESC,m.updated_at DESC,m.id LIMIT ?")
            with self._connect() as conn:
                return conn.execute(sql, [*score_args, *join_args, *args, limit]).fetchall()

        def _build_concept_units(allow_cjk3_split: bool) -> tuple[list[dict[str, Any]], list[str], bool]:
            units: list[dict[str, Any]] = []
            extra_snip: list[str] = []
            any_syn = False
            for raw_tok in tokens:
                tok_syns = _expand_token_synonyms(raw_tok)
                sub = _CJK_BOUNDARY_RE.findall(raw_tok)
                parts = sub if len(sub) > 1 else [raw_tok]
                for part in parts:
                    if re.fullmatch(r"[\u4e00-\u9fff]+", part):
                        cleaned = [seg for seg in _CJK_CONNECTOR_RE.split(part) if seg] or [part]
                        for seg in cleaned:
                            syns = list(dict.fromkeys([*_expand_token_synonyms(seg), *tok_syns]))[:6]
                            if syns:
                                any_syn = True
                                extra_snip.extend(syns)
                            if len(seg) >= 4:
                                bgs = list(dict.fromkeys(seg[i:i + 2] for i in range(len(seg) - 1)))[:24]
                                min_h = min(len(bgs), max(2, (len(seg) + 1) // 2))
                                extra_snip.extend(bgs)
                                units.append({"kind": "compound", "bgs": bgs, "min_hits": min_h, "syns": syns})
                            elif len(seg) == 3 and allow_cjk3_split:
                                bgs = [seg[0:2], seg[1:3]]
                                extra_snip.extend(bgs)
                                units.append({"kind": "cjk3", "term": seg, "bgs": bgs, "syns": syns})
                            else:
                                extra_snip.append(seg)
                                units.append({"kind": "term", "term": seg, "syns": syns})
                    else:
                        syns = list(dict.fromkeys([*_expand_token_synonyms(part), *tok_syns]))[:6]
                        if syns:
                            any_syn = True
                            extra_snip.extend(syns)
                        extra_snip.append(part)
                        units.append({"kind": "term", "term": part, "syns": syns})
            return units, extra_snip, any_syn

        def _run_concept_query(units: list[dict[str, Any]], *, require_all: bool, penalty: float) -> list[sqlite3.Row]:
            if not units:
                return []
            conditions: list[str] = []
            where_args: list[Any] = []
            score_args: list[Any] = [ws, ws, ws, ws, ws, penalty]
            unit_match_exprs_where: list[str] = []
            unit_score_exprs: list[str] = []

            for unit in units:
                syns: list[str] = unit.get("syns") or []
                or_clauses: list[str] = []
                or_args: list[Any] = []
                score_pieces: list[str] = []
                if unit["kind"] == "compound":
                    bgs = unit["bgs"]
                    min_h = unit["min_hits"]
                    hit_sum = "(" + " + ".join(f"(CASE WHEN {column} LIKE ? ESCAPE '\\' THEN 1 ELSE 0 END)" for _ in bgs) + ")"
                    or_clauses.append(f"({hit_sum} >= ?)")
                    or_args.extend(like(bg) for bg in bgs)
                    or_args.append(min_h)
                    w_sum = "(" + " + ".join(_term_field_score_sql(score_args, bg) for bg in bgs) + ")"
                    score_pieces.append(f"(({w_sum}) / {8.0 * len(bgs)})")
                elif unit["kind"] == "cjk3":
                    term = unit["term"]
                    bgs = unit["bgs"]
                    or_clauses.append(f"({column} LIKE ? ESCAPE '\\')")
                    or_args.append(like(term))
                    hit_sum = "(" + " + ".join(f"(CASE WHEN {column} LIKE ? ESCAPE '\\' THEN 1 ELSE 0 END)" for _ in bgs) + ")"
                    or_clauses.append(f"({hit_sum} >= 2)")
                    or_args.extend(like(bg) for bg in bgs)
                    score_pieces.append(f"({_term_field_score_sql(score_args, term)} / 8.0)")
                    w_bg = "(" + " + ".join(_term_field_score_sql(score_args, bg) for bg in bgs) + ")"
                    score_pieces.append(f"(({w_bg}) / {16.0 * len(bgs)})")
                else:
                    term = unit["term"]
                    or_clauses.append(f"({column} LIKE ? ESCAPE '\\')")
                    or_args.append(like(term))
                    score_pieces.append(f"({_term_field_score_sql(score_args, term)} / 8.0)")

                for alt in syns:
                    or_clauses.append(f"({column} LIKE ? ESCAPE '\\')")
                    or_args.append(like(alt))
                    score_pieces.append(f"({_term_field_score_sql(score_args, alt)} * 0.85 / 8.0)")

                combined_cond = "(" + " OR ".join(or_clauses) + ")"
                if require_all:
                    conditions.append(combined_cond)
                    where_args.extend(or_args)
                else:
                    unit_match_exprs_where.append(f"(CASE WHEN {combined_cond} THEN 1 ELSE 0 END)")
                    where_args.extend(or_args)
                unit_score_exprs.append("(" + " + ".join(score_pieces) + ")")

            if not require_all:
                quorum = 1 if len(units) <= 3 else (len(units) + 1) // 2
                matched_sum = "(" + " + ".join(unit_match_exprs_where) + ")"
                conditions.append(f"{matched_sum} >= ?")
                where_args.append(quorum)

            _base_filters(conditions, where_args)
            total_unit_score = "(" + " + ".join(unit_score_exprs) + f") / {float(len(units))}"
            sql = (
                "SELECT m.*, (" + affinity + ")" + recall_boost + " * ? * MAX(" + total_unit_score + ", 1e-9)"
                " AS score FROM memories m WHERE " + " AND ".join(conditions) +
                " ORDER BY score DESC,m.updated_at DESC,m.id LIMIT ?"
            )
            with self._connect() as conn:
                return conn.execute(sql, [*score_args, *where_args, limit]).fetchall()

        fts_and = " AND ".join('"' + token.replace('"', '""') + '"' for token in long) if long else ""
        rows = _run_query(long, short, [], fts_and, penalty=1.0)
        snippet_terms: list[str] = []
        if not rows:
            seg_long, seg_short, cjk_compounds, snippet_terms = _segment_search_tokens(tokens)
            if (seg_long != long or seg_short != short or cjk_compounds) and (seg_long or seg_short or cjk_compounds):
                seg_fts_and = " AND ".join('"' + token.replace('"', '""') + '"' for token in seg_long) if seg_long else ""
                rows = _run_query(seg_long, seg_short, cjk_compounds, seg_fts_and, penalty=0.85)
        # Pass 2b: Query-side bilingual/technical synonym concept AND (zero index bloat).
        if not rows:
            syn_units, syn_snip, has_syns = _build_concept_units(allow_cjk3_split=False)
            if has_syns and syn_units:
                rows = _run_concept_query(syn_units, require_all=True, penalty=0.65)
                if rows:
                    snippet_terms.extend(syn_snip)
        # Pass 3: Pure long-term FTS OR first, then multi-token Quorum fallback across segmented sub-units.
        if not rows and len(long) > 1 and not short:
            fts_or = " OR ".join('"' + token.replace('"', '""') + '"' for token in long)
            rows = _run_query(long, [], [], fts_or, penalty=0.2, inactive_or=True)
        if not rows and len(tokens) > 1:
            q_units, q_snip, _ = _build_concept_units(allow_cjk3_split=True)
            if len(q_units) > 1:
                rows = _run_concept_query(q_units, require_all=False, penalty=0.2)
                if rows:
                    snippet_terms.extend(q_snip)

        records = [self._row(row) for row in rows]
        if not snippet_terms:
            _, _, _, seg_snip = _segment_search_tokens(tokens)
            snippet_terms.extend(seg_snip)
        fallback_terms = sorted(dict.fromkeys(snippet_terms), key=len, reverse=True) if snippet_terms else []

        for record in records:
            prose_raw = "" if record.raw_memory.lstrip().startswith("{") else record.raw_memory
            body_source = record.summary if record.summary else prose_raw
            record.body_chars = len(body_source)
            record.body_lines = len(body_source.splitlines())
            picked = _best_dense_snippet(record.summary, tokens, fallback_terms)
            if picked is None and prose_raw:
                picked = _best_dense_snippet(prose_raw, tokens, fallback_terms)
            if picked is not None:
                record.matched_snippet, record.match_line, record.match_heading = picked
            else:
                record.matched_snippet = record.summary[:200]
                record.match_line = 1 if body_source else None
                record.match_heading = None
        return records

    def deactivate_by_slugs(self, slugs: list[str], *, valid_to: int | None = None,
                            reason: str = "superseded", exclude_ids: list[str] | None = None,
                            allowed_applicabilities: tuple[str, ...] | list[str] | None = None,
                            exact_ids: bool = False) -> int:
        if not slugs:
            return 0
        timestamp = int(time.time()) if valid_to is None else valid_to
        count = 0
        for slug in dict.fromkeys(slugs):
            with self._connect() as conn:
                column = (
                    "id"
                    if exact_ids
                    or conn.execute(
                        "SELECT 1 FROM memories WHERE id=? AND is_active=1 AND clean_status='active'",
                        (slug,),
                    ).fetchone()
                    else "slug"
                )
                ids = [row[0] for row in conn.execute("SELECT id,applicability FROM memories WHERE " + column + "=? AND is_active=1 AND clean_status='active'", (slug,))
                       if row[0] not in (exclude_ids or []) and (allowed_applicabilities is None or row[1] in allowed_applicabilities)]
            for record_id in ids:
                record = self.get_record(record_id)
                if record:
                    record.is_active = 0
                    record.clean_status = reason
                    record.valid_to = timestamp
                    self._update_status(record)
                    count += 1
        return count

    def pending_consolidations(self) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT id,superseded_ids,sync_required FROM pending_consolidations ORDER BY rowid"
            ).fetchall()
        result = []
        for row in rows:
            ids = json.loads(row["superseded_ids"])
            if not isinstance(ids, list) or not all(isinstance(item, str) and item for item in ids):
                raise ValueError("invalid pending consolidation")
            result.append({"id": row["id"], "superseded_ids": ids,
                           "sync_required": bool(row["sync_required"])})
        return result

    def finish_pending_consolidation(self, pending_id: str) -> None:
        with self._state.lock("storage", timeout=30), self._connect() as conn:
            conn.execute("DELETE FROM pending_consolidations WHERE id=?", (pending_id,))
            conn.commit()

    def finish_pending_retirements(self, pending_id: str) -> None:
        with self._state.lock("storage", timeout=30), self._connect() as conn:
            conn.execute("UPDATE pending_consolidations SET superseded_ids='[]' WHERE id=?", (pending_id,))
            conn.commit()

    def _update_status(
        self,
        record: MemoryRecord,
        *,
        _storage_locked: bool = False,
        _consolidation_locked: bool = False,
    ) -> None:
        storage_lock = contextlib.nullcontext() if _storage_locked else self._state.lock("storage", timeout=30)
        with storage_lock:
            path = self._managed_path(record.source_file)
            shared_handbook = False
            if path is None:
                candidate = self._path(record.source_file)
                if candidate is not None:
                    candidate = candidate.resolve()
                    if candidate.name == "SKILL.md" and candidate.parent.parent == (self.memory_home / "runbooks").resolve():
                        path = candidate
                    elif record.category == "task_group" and candidate == (self.memory_home / "knowledge_base/memory.md").resolve():
                        path, shared_handbook = candidate, True
            cons_lock = (
                self._state.lock("consolidation", timeout=30)
                if shared_handbook and not _consolidation_locked
                else contextlib.nullcontext()
            )
            with cons_lock:
                original = path.read_text(encoding="utf-8") if path and path.is_file() else None
                if original is not None:
                    fm = _split_frontmatter(original)
                    if shared_handbook:
                        metadata, body = _parse_markdown(original)
                        statuses = _get_task_group_meta(metadata)
                        if not isinstance(statuses, dict):
                            raise ValueError("invalid task group status metadata")
                        statuses[record.id] = {"is_active": record.is_active, "clean_status": record.clean_status,
                                               "valid_to": record.valid_to}
                        header = fm[0].rstrip("\r\n") + "\n" if fm is not None else ""
                        line = "trimemory_task_groups: " + json.dumps(statuses, ensure_ascii=False)
                        pattern = r"(?m)^(?:trimemory_task_groups|agent_memory_task_groups):.*$"
                        if re.search(pattern, header):
                            header = re.sub(pattern, lambda _: line, header, count=1)
                        else:
                            header += line + "\n"
                    elif fm is not None:
                        raw_head, raw_body = fm
                        header = raw_head.rstrip("\r\n") + "\n"
                        body = raw_body.lstrip("\r\n")
                        values = {"id": record.id, "is_active": record.is_active,
                                  "clean_status": record.clean_status, "valid_to": record.valid_to}
                        for key, value in values.items():
                            line = key + ": " + json.dumps(value, ensure_ascii=False)
                            pattern = r"(?m)^" + re.escape(key) + r":.*$"
                            if re.search(pattern, header):
                                header = re.sub(pattern, lambda _: line, header, count=1)
                            else:
                                header += line + "\n"
                    else:
                        body = original
                        header = self._markdown(record).split("---\n", 2)[1]
                    updated = "---\n" + header + "---\n\n" + body
                    _atomic_text(path, updated)
                    if not shared_handbook:
                        record.source_sha256 = hashlib.sha256(updated.encode("utf-8")).hexdigest()
                try:
                    with self._connect() as conn:
                        conn.execute("UPDATE memories SET is_active=?,clean_status=?,valid_to=?,source_sha256=? WHERE id=?",
                                     (record.is_active, record.clean_status, record.valid_to, record.source_sha256, record.id))
                        conn.commit()
                except Exception:
                    if original is not None:
                        _atomic_text(path, original)
                    raise

    def archive_record(
        self,
        id_or_slug: str,
        *,
        active: bool = False,
        _storage_locked: bool = False,
        _consolidation_locked: bool = False,
    ) -> MemoryRecord | None:
        record = self.get_record(id_or_slug)
        if record is None:
            return None
        record.is_active = int(active)
        record.clean_status = "active" if active else "archived"
        record.valid_to = None if active else int(time.time())
        self._update_status(
            record,
            _storage_locked=_storage_locked,
            _consolidation_locked=_consolidation_locked,
        )
        return record

    def delete_record(self, id_or_slug: str) -> bool:
        with self._state.lock("storage", timeout=30):
            record = self.get_record(id_or_slug)
            if not record:
                return False
            with self._connect() as conn:
                conn.execute("DELETE FROM memories WHERE id=?", (record.id,))
                conn.commit()
            path = self._managed_path(record.source_file)
            if path:
                path.unlink(missing_ok=True)
                if record.category == "runbook" and path.name == "SKILL.md":
                    try:
                        path.parent.rmdir()
                    except OSError:
                        pass
            return True

    def count_dirty_records(self) -> int:
        with self._connect() as conn:
            return conn.execute("SELECT count(*) FROM memories WHERE is_active=1 AND clean_status='active' "
                                "AND (consolidated_at IS NULL OR updated_at>consolidated_at)").fetchone()[0]

    def get_dirty_records(
        self,
        *,
        max_chars: int = 80000,
        exclude_ids: set[str] | list[str] | tuple[str, ...] | None = None,
    ) -> list[MemoryRecord]:
        excluded = set(exclude_ids or ())
        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM memories WHERE is_active=1 AND clean_status='active' "
                                "AND (consolidated_at IS NULL OR updated_at>consolidated_at) ORDER BY updated_at,id")
            result = []
            used = 0
            for row in rows:
                record = self._row(row)
                if record.id in excluded:
                    continue
                size = len(record.summary) + len(record.raw_memory)
                if result and used + size > max_chars:
                    break
                result.append(record)
                used += size
            return result

    def mark_consolidated(self, ids: list[str], timestamp: int | None = None) -> int:
        if not ids:
            return 0
        with self._state.lock("storage", timeout=30), self._connect() as conn:
            result = conn.execute("UPDATE memories SET consolidated_at=? WHERE id IN (" +
                                  ",".join("?" for _ in ids) + ")", [int(time.time()) if timestamp is None else timestamp, *ids])
            conn.commit()
            return result.rowcount

    def read_l0_summary(self, view: str = "default") -> str:
        if view not in ("default", "shared", "agy", "codex"):
            raise ValueError("invalid L0 view")
        index = self.memory_home / "index"
        if view in ("default", "shared"):
            path = index / "summary_shared.md"
            if not path.exists():
                path = index / "memory_summary.md"
        else:
            path = index / ("summary_" + view + ".md")
            if not path.exists():
                shared = self.read_l0_summary("shared")
                return self._compile_view(shared, self._load_specific(view, shared), client=view)
        return path.read_text(encoding="utf-8") if path.exists() else ""

    def read_l0_views(self) -> dict[str, str]:
        with self._state.lock("consolidation", timeout=30):
            return {view: self.read_l0_summary(view) for view in ("shared", "agy", "codex")}

    def read_l1_handbook(self) -> str:
        path = self.memory_home / "knowledge_base/memory.md"
        return path.read_text(encoding="utf-8") if path.exists() else ""

    def _sync_task_groups(self, conn: sqlite3.Connection, handbook: str, now: int) -> None:
        metadata, _ = _parse_markdown(handbook)
        statuses = _get_task_group_meta(metadata)
        if not isinstance(statuses, dict):
            raise ValueError("invalid task group status metadata")
        present = set()
        for grp in parse_l1_groups(handbook, statuses):
            title = grp.title
            chunk = handbook[grp.start:grp.end]
            body = chunk.partition("\n")[2].strip()
            rid = grp.record_id
            present.add(rid)
            row = conn.execute("SELECT * FROM memories WHERE id=?", (rid,)).fetchone()
            record = self._row(row) if row else MemoryRecord(
                id=rid, source_agent="stage2", slug="task-group-" + uuid.uuid5(uuid.NAMESPACE_URL, title).hex[:12],
                category="task_group", title=title, created_at=now, valid_from=now)
            record.title, record.summary, record.source_file = title, body, "knowledge_base/memory.md"
            _task_group_metadata(body, record)
            record.updated_at = record.consolidated_at = now
            status = statuses.get(rid, {})
            if isinstance(status, dict) and status:
                record.is_active = _safe_bool_int(status.get("is_active"), record.is_active)
                record.clean_status = str(status.get("clean_status") or record.clean_status)
                record.valid_to = _safe_opt_int(status.get("valid_to"), record.valid_to)
            elif record.clean_status == "superseded":
                record.is_active, record.clean_status, record.valid_to = 1, "active", None
            _upsert_sql(conn, record)
        rows = conn.execute("SELECT id FROM memories WHERE category='task_group'").fetchall()
        for row in rows:
            if row["id"] not in present:
                conn.execute("UPDATE memories SET is_active=0,clean_status=CASE WHEN clean_status='active' THEN 'superseded' ELSE clean_status END,valid_to=COALESCE(valid_to,?) WHERE id=?", (now, row["id"]))

    @staticmethod
    def _rule_lists(summary: str) -> dict[str, list[str]]:
        return {"tips": section_rule_blocks(summary, "General Tips"),
                "preferences": section_rule_blocks(summary, "User preferences")}

    @classmethod
    def _specific_rules(cls, shared: str, rules: dict[str, list[str]]) -> dict[str, list[str]]:
        keys = {bullet_key(item) for values in cls._rule_lists(shared).values() for item in values}
        result: dict[str, list[str]] = {}
        for name in ("tips", "preferences"):
            result[name] = []
            for item in rules.get(name, []):
                key = bullet_key(item)
                if key and key not in keys:
                    result[name].append(item)
                    keys.add(key)
        return result

    def _load_specific(self, client: str, shared: str) -> dict[str, list[str]]:
        index = self.memory_home / "index"
        path = index / (client + "_only_rules.json")
        if path.exists():
            rules = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(rules, dict) or any(not isinstance(rules.get(name), list) or
                    any(not isinstance(item, str) for item in rules[name]) for name in ("tips", "preferences")):
                raise ValueError("invalid client-only rules: " + client)
        else:
            legacy = index / ("summary_" + client + ".md")
            rules = self._rule_lists(legacy.read_text(encoding="utf-8")) if legacy.exists() else {"tips": [], "preferences": []}
        return self._specific_rules(shared, rules)

    @classmethod
    def _compile_view(cls, shared: str, specific: dict[str, list[str]], client: str = "") -> str:
        result = shared
        shared_rules = cls._rule_lists(shared)
        for name, heading in (("preferences", "User preferences"), ("tips", "General Tips")):
            if specific[name]:
                result = _replace_section(result, heading, shared_rules[name] + specific[name])
        return _filter_whats_in_memory(result, client)

    def _write_files(self, files: dict[str, str]) -> None:
        originals = {name: (self.memory_home / name).read_bytes() if (self.memory_home / name).exists() else None for name in files}
        try:
            for name, value in files.items():
                _atomic_text(self.memory_home / name, value)
        except Exception:
            for name, value in originals.items():
                path = self.memory_home / name
                if value is None:
                    path.unlink(missing_ok=True)
                else:
                    _atomic_text(path, value.decode("utf-8"))
            raise

    @staticmethod
    def _rules_json(rules: Any) -> str:
        return json.dumps(rules, ensure_ascii=False, indent=2) + "\n"

    def apply_consolidation_patch(self, patch: ConsolidationPatch, *, allow_shrink: bool = False,
                                  allowed_revoked_bullets: set[str] | None = None,
                                  pending_superseded_ids: list[str] | None = None,
                                  pending_sync: bool = False) -> dict[str, Any]:
        with self._state.lock("storage", timeout=30), self._state.lock("consolidation", timeout=30):
            old_l0 = self.read_l0_summary()
            old_l1 = self.read_l1_handbook()
            if not allow_shrink:
                metadata, _ = _parse_markdown(old_l1)
                validate_l1_narratives(old_l1, patch.updated_l1_handbook,
                                      group_statuses=_get_task_group_meta(metadata),
                                      revoked_groups=patch.revoked_l1_groups)
            for heading in ("General Tips", "User preferences"):
                if not allow_shrink:
                    old_keys = {bullet_key(item) for item in section_rule_blocks(old_l0, heading)}
                    new_keys = {bullet_key(item) for item in section_rule_blocks(patch.updated_l0_summary, heading)}
                    allowed = {bullet_key(item) for item in (allowed_revoked_bullets or set())} | set(patch.rescoping_revoked)
                    if old_keys - new_keys - allowed:
                        raise SafetyGateError("refusing to remove protected rules from " + heading)
            backup_dir = self.memory_home / "index/.backups"
            backup_dir.mkdir(parents=True, exist_ok=True)
            stamp = str(time.time_ns())
            new_l1 = _preserve_group_status(old_l1, patch.updated_l1_handbook)
            _atomic_text(backup_dir / ("memory_summary." + stamp + ".bak.md"), old_l0)
            _atomic_text(backup_dir / ("memory." + stamp + ".bak.md"), old_l1)
            for name in ("summary_shared.md", "summary_agy.md", "summary_codex.md", "agy_only_rules.json", "codex_only_rules.json"):
                source = self.memory_home / "index" / name
                if source.exists():
                    _atomic_text(backup_dir / (name + "." + stamp + ".bak"), source.read_text(encoding="utf-8"))
            now = int(time.time())
            overlays = {}
            for client in ("agy", "codex"):
                proposed = getattr(patch, "updated_l0_" + client)
                if proposed.strip():
                    rules = self._rule_lists(proposed)
                else:
                    rules = self._load_specific(client, old_l0)
                    revoked = {bullet_key(item) for item in (allowed_revoked_bullets or set())} | set(patch.rescoping_revoked)
                    rules = {key: [item for item in values if bullet_key(item) not in revoked]
                             for key, values in rules.items()}
                overlays[client] = self._specific_rules(patch.updated_l0_summary, rules)
            files = {
                "index/memory_summary.md": patch.updated_l0_summary,
                "index/summary_shared.md": patch.updated_l0_summary,
                "index/summary_agy.md": self._compile_view(patch.updated_l0_summary, overlays["agy"], client="agy"),
                "index/summary_codex.md": self._compile_view(patch.updated_l0_summary, overlays["codex"], client="codex"),
                "index/agy_only_rules.json": self._rules_json(overlays["agy"]),
                "index/codex_only_rules.json": self._rules_json(overlays["codex"]),
                "knowledge_base/memory.md": new_l1,
                "index/general_tips.json": json.dumps(section_rule_blocks(patch.updated_l0_summary, "General Tips"), ensure_ascii=False, indent=2) + "\n",
                "index/user_preferences.json": json.dumps(section_rule_blocks(patch.updated_l0_summary, "User preferences"), ensure_ascii=False, indent=2) + "\n",
                "index/consolidation_state.json": json.dumps({"updated_at": now, "changelog": patch.changelog,
                                                                "processed_ids": patch.processed_ids}, ensure_ascii=False, indent=2) + "\n",
            }
            originals = {name: (self.memory_home / name).read_bytes() if (self.memory_home / name).exists() else None for name in files}
            pending_id = uuid.uuid4().hex if pending_superseded_ids or pending_sync else ""
            try:
                for name, content in files.items():
                    _atomic_text(self.memory_home / name, content)
                with self._connect() as conn:
                    self._sync_task_groups(conn, new_l1, now)
                    marked = 0
                    if patch.processed_ids:
                        cursor = conn.execute("UPDATE memories SET consolidated_at=? WHERE id IN (" +
                                              ",".join("?" for _ in patch.processed_ids) + ")",
                                              [now, *patch.processed_ids])
                        marked = cursor.rowcount
                    if pending_id:
                        conn.execute(
                            "INSERT INTO pending_consolidations(id,superseded_ids,sync_required) VALUES(?,?,?)",
                            (pending_id, json.dumps(list(dict.fromkeys(pending_superseded_ids or []))), int(pending_sync)),
                        )
                    conn.commit()
            except Exception:
                for name, original in originals.items():
                    path = self.memory_home / name
                    if original is None:
                        path.unlink(missing_ok=True)
                    else:
                        _atomic_text(path, original.decode("utf-8"))
                raise
            _prune_index_backups(backup_dir, keep=20)
            return {"processed": marked, "processed_count": marked, "updated_at": now, "backup": str(backup_dir)}

    def get_rules(self, view: str = "default") -> dict[str, Any]:
        if view not in ("default", "shared", "agy", "codex", "agy_only", "codex_only"):
            raise ValueError("invalid L0 view")
        with self._state.lock("consolidation", timeout=30):
            shared = self.read_l0_summary("shared")
            shared_rules = self._rule_lists(shared)
            if view in ("default", "shared"):
                return {**shared_rules, "readonly": False}
            client = view.removesuffix("_only")
            specific = self._load_specific(client, shared)
            if view.endswith("_only"):
                return {**specific, "readonly": False}
            return {"tips": shared_rules["tips"] + specific["tips"],
                    "preferences": shared_rules["preferences"] + specific["preferences"],
                    "shared_tips": shared_rules["tips"], "shared_preferences": shared_rules["preferences"],
                    "specific_tips": specific["tips"], "specific_preferences": specific["preferences"],
                    "readonly": True}

    def save_rules(self, *, tips: list[str], preferences: list[str], view: str = "default") -> dict[str, Any]:
        if view in ("agy", "codex"):
            raise ValueError("compiled client view is read-only; edit 'shared', 'agy_only', or 'codex_only'")
        if view not in ("default", "shared", "agy_only", "codex_only"):
            raise ValueError("invalid L0 view")
        with self._state.lock("consolidation", timeout=30):
            summary = self.read_l0_summary("shared")
            if view in ("default", "shared"):
                overlays = {client: self._load_specific(client, summary) for client in ("agy", "codex")}
                text = _replace_section(summary, "User preferences", preferences)
                text = _replace_section(text, "General Tips", tips)
                lists = self._rule_lists(text)
                files = {"index/general_tips.json": self._rules_json(lists["tips"]),
                         "index/user_preferences.json": self._rules_json(lists["preferences"]),
                         "index/memory_summary.md": text, "index/summary_shared.md": text}
                for client in ("agy", "codex"):
                    specific = self._specific_rules(text, overlays[client])
                    files["index/" + client + "_only_rules.json"] = self._rules_json(specific)
                    files["index/summary_" + client + ".md"] = self._compile_view(text, specific, client=client)
                result = {**lists, "readonly": False}
            else:
                client = view.removesuffix("_only")
                specific = self._specific_rules(summary, {"tips": tips, "preferences": preferences})
                files = {"index/" + client + "_only_rules.json": self._rules_json(specific),
                         "index/summary_" + client + ".md": self._compile_view(summary, specific, client=client),
                         "index/memory_summary.md": summary}
                if not (self.memory_home / "index/summary_shared.md").exists():
                    files["index/summary_shared.md"] = summary
                self._write_files(files)
                return {**specific, "readonly": False}
            self._write_files(files)
            return result

    def reindex_from_markdown(self) -> dict[str, Any]:
        files = [(p, "rollout") for p in sorted((self.memory_home / "rollouts").glob("*.md"))]
        files += [(p, "note") for p in sorted((self.memory_home / "notes").glob("*.md"))]
        files += [(p, "runbook") for p in sorted((self.memory_home / "runbooks").glob("*/SKILL.md"))]
        counts = {"rollout": 0, "note": 0, "runbook": 0, "task_group": 0}
        for path, category in files:
            raw_bytes = path.read_bytes()
            current_sha = hashlib.sha256(raw_bytes).hexdigest()
            rel = str(path.relative_to(self.memory_home))
            with self._connect() as conn:
                row = conn.execute("SELECT * FROM memories WHERE source_file=? OR source_file=? LIMIT 1", (rel, str(path))).fetchone()
            if row and row["source_sha256"] and row["source_sha256"] == current_sha:
                if category in ("note", "runbook") and _has_unstripped_frontmatter(row["summary"] or ""):
                    clean_cached = _strip_frontmatter_summary(raw_bytes.decode("utf-8"))
                    if clean_cached and clean_cached != (row["summary"] or "").strip():
                        with self._state.lock("storage", timeout=30), self._connect() as conn:
                            conn.execute("UPDATE memories SET summary=? WHERE id=?", (clean_cached, row["id"]))
                            conn.commit()
                counts[category] += 1
                continue
            meta, body = _parse_markdown(raw_bytes.decode("utf-8"))
            rid = str(meta.get("id") or meta.get("thread_id") or (row["id"] if row else uuid.uuid5(uuid.NAMESPACE_URL, rel)))
            with self._connect() as conn:
                exact_row = conn.execute("SELECT * FROM memories WHERE id=?", (rid,)).fetchone()
            old = self._row(exact_row) if exact_row else (self._row(row) if row else None)
            if row is None and old is not None and old.source_file and old.source_file != rel and (self.memory_home / old.source_file).is_file():
                counts[category] += 1
                continue
            old_content = (old.title, old.summary.strip(), list(old.tags), old.category, old.workspace,
                           old.applicability, old.raw_memory) if old else None
            old_summary = old.summary.strip() if old else None
            old_updated = old.updated_at if old else 0
            title_match = re.search(r"(?m)^#\s+(.+)$", body)
            title = str(title_match.group(1) if title_match else meta.get("title") or path.stem)
            summary = re.sub(r"^#\s+[^\n]+\n+", "", body, count=1).strip() or body.strip()
            now = int(path.stat().st_mtime)
            initial_slug = path.parent.name if category == "runbook" else path.stem
            record = old or MemoryRecord(id=rid, source_agent="codex", slug=initial_slug, category=category, title=title, applicability="unknown")
            record.title, record.summary, record.source_file = title, summary, rel
            if isinstance(meta.get("raw_memory"), str):
                record.raw_memory = meta["raw_memory"]
            try:
                extraction = json.loads(record.raw_memory)
            except (TypeError, ValueError):
                extraction = None
            # A Markdown body can be edited without changing its stored extraction.
            # Reconcile it on both normal reindex and database reconstruction.
            if ((old_summary is not None and old_summary != summary.strip()) or
                    (isinstance(extraction, dict) and isinstance(extraction.get("rollout_summary"), str)
                     and extraction["rollout_summary"].strip() != summary.strip())):
                if isinstance(extraction, dict) and "rollout_summary" in extraction:
                    extraction["rollout_summary"] = summary
                    for field in ("extracted_preferences", "extracted_tips"):
                        explicit = meta.get(field)
                        extraction[field] = explicit if isinstance(explicit, list) and all(isinstance(v, str) for v in explicit) else []
                    record.raw_memory = json.dumps(extraction, ensure_ascii=False)
            if "workspace" in meta:
                record.workspace = str(meta["workspace"] or "")
            elif "cwd" in meta:
                record.workspace = str(meta["cwd"] or "")
            if "applicability" in meta:
                record.applicability = _applicability(meta["applicability"])
            if "transcript_path" in meta and str(meta.get("transcript_path") or "").strip():
                record.transcript_path = str(meta["transcript_path"]).strip()
            record.source_agent = str(meta.get("source_agent") or record.source_agent)
            record.slug = str(meta.get("slug") or record.slug)
            record.category = str(meta.get("category") or record.category)
            record.tags = meta.get("tags") if isinstance(meta.get("tags"), list) else record.tags
            record.created_at = _safe_int(meta.get("created_at"), record.created_at or now)
            record.updated_at = _safe_int(meta.get("updated_at"), record.updated_at or now)
            record.valid_from = _safe_int(meta.get("valid_from"), record.valid_from or now)
            if "is_active" in meta:
                record.is_active = _safe_bool_int(meta["is_active"], record.is_active)
            if "clean_status" in meta:
                record.clean_status = str(meta["clean_status"])
            for field in ("consolidated_at", "last_recalled_at", "valid_to"):
                # Consolidation and recall are updated in SQLite without rewriting
                # Markdown; the file's frontmatter may contain an older value.
                if field in meta and (old is None or field == "valid_to"):
                    setattr(record, field, _safe_opt_int(meta[field], getattr(record, field)))
            if old is None and "recall_count" in meta:
                record.recall_count = _safe_int(meta.get("recall_count"), 0)
            changed = bool(old_content is not None and old_content !=
                           (record.title, record.summary.strip(), record.tags, record.category, record.workspace,
                            record.applicability, record.raw_memory))
            if changed:
                record.updated_at = max(int(time.time()), int(old_updated) + 1)
            record.source_sha256 = current_sha
            self.upsert_record(record, write_markdown=False, preserve_consolidated=not changed)
            counts[category] += 1
        handbook = self.read_l1_handbook()
        handbook_metadata, _ = _parse_markdown(handbook)
        group_status = _get_task_group_meta(handbook_metadata)
        if not isinstance(group_status, dict):
            raise ValueError("invalid task group status metadata")
        present_groups: set[str] = set()
        now_ts = int(time.time())
        for grp in parse_l1_groups(handbook, group_status):
            title = grp.title
            body = handbook[grp.start:grp.end].partition("\n")[2].strip()
            rid = grp.record_id
            present_groups.add(rid)
            with self._connect() as conn:
                old_row = conn.execute("SELECT * FROM memories WHERE id=?", (rid,)).fetchone()
            old = self._row(old_row) if old_row else None
            old_content = (old.summary, old.workspace, old.applicability) if old else None
            old_updated = old.updated_at if old else 0
            record = old or MemoryRecord(id=rid, source_agent="stage2", slug="task-group-" + uuid.uuid5(uuid.NAMESPACE_URL, title).hex[:12], category="task_group", title=title)
            record.title = title
            record.summary = body
            record.source_file = "knowledge_base/memory.md"
            _task_group_metadata(body, record)
            status = group_status.get(rid, {})
            if isinstance(status, dict) and status:
                record.is_active = _safe_bool_int(status.get("is_active"), record.is_active)
                record.clean_status = str(status.get("clean_status") or record.clean_status)
                record.valid_to = _safe_opt_int(status.get("valid_to"), record.valid_to)
            elif record.clean_status == "superseded":
                record.is_active, record.clean_status, record.valid_to = 1, "active", None
            changed = old_content is not None and old_content != (record.summary, record.workspace, record.applicability)
            if changed:
                record.updated_at = max(now_ts, int(old_updated) + 1)
            self.upsert_record(record, write_markdown=False, preserve_consolidated=not changed)
            counts["task_group"] += 1
        with self._state.lock("storage", timeout=30), self._connect() as conn:
            tg_rows = conn.execute("SELECT id FROM memories WHERE category='task_group'").fetchall()
            retired_tg = False
            for tg_row in tg_rows:
                if tg_row["id"] not in present_groups:
                    conn.execute(
                        "UPDATE memories SET is_active=0,"
                        "clean_status=CASE WHEN clean_status='active' THEN 'superseded' ELSE clean_status END,"
                        "valid_to=COALESCE(valid_to,?) WHERE id=?",
                        (now_ts, tg_row["id"]),
                    )
                    retired_tg = True
            if retired_tg:
                conn.commit()
        # Keep potentially recoverable database records intact; report missing
        # sources so a caller can choose restoration or explicit deletion.
        with self._connect() as conn:
            indexed_sources = conn.execute(
                "SELECT id,source_file,is_active,clean_status FROM memories "
                "WHERE source_file IS NOT NULL AND source_file!='' ORDER BY id"
            ).fetchall()
        counts["missing_sources"] = [
            {"id": row["id"], "source_file": row["source_file"],
             "is_active": bool(row["is_active"]), "clean_status": row["clean_status"]}
            for row in indexed_sources if not self._path(row["source_file"]).is_file()
        ]
        return counts

    @contextlib.contextmanager
    def acquire_all_locks(self, timeout: float = 30.0) -> Iterator[None]:
        deadline = time.monotonic() + timeout
        with contextlib.ExitStack() as stack:
            for name in ("consolidate", "state", "storage", "consolidation"):
                stack.enter_context(self._state.lock(name, timeout=max(0.0, deadline - time.monotonic())))
            yield

    def create_backup(
        self,
        destination: str | Path | None = None,
        *,
        dest_dir: str | Path | None = None,
        label: str = "manual",
        keep_auto: int = 10,
    ) -> dict[str, Any]:
        raw_dest = destination if destination is not None else dest_dir
        is_auto = raw_dest is None
        safe_label = re.sub(r"[^A-Za-z0-9_.-]+", "-", (label or "").strip()).strip(".-")
        prefix = (safe_label + "-") if safe_label and safe_label != "manual" else ""
        dest_path = (
            Path(raw_dest).expanduser().resolve()
            if raw_dest is not None
            else self.memory_home / "backups" / (
                prefix + datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ") + "-" + uuid.uuid4().hex[:8]
            )
        )
        directories = ("index", "knowledge_base", "rollouts", "notes", "runbooks", "archive", "sync")
        if dest_path == self.memory_home or any(
                dest_path == (self.memory_home / name).resolve() or
                (self.memory_home / name).resolve() in dest_path.parents for name in directories + ("storage",)):
            raise ValueError("backup destination cannot be inside copied data")
        if dest_path.exists() and (not dest_path.is_dir() or any(dest_path.iterdir())):
            raise ValueError("backup destination must be an empty directory")
        existed = dest_path.exists()
        with self.acquire_all_locks():
            _prune_index_backups(self.memory_home / "index/.backups", keep=20)
            prune_sync_backups(self.memory_home / "sync/backups", keep=20)
            dest_path.mkdir(parents=True, exist_ok=True)
            try:
                storage = dest_path / "storage"
                storage.mkdir()
                backup_db_path = storage / "memory.sqlite"
                with contextlib.closing(sqlite3.connect(str(self.db_path), timeout=10.0)) as source:
                    with contextlib.closing(sqlite3.connect(str(backup_db_path), timeout=10.0)) as target:
                        source.backup(target)
                # Slim only the backup copy by dropping rebuildable FTS5 pages and vacuuming.
                with contextlib.closing(
                    sqlite3.connect(str(backup_db_path), timeout=10.0, isolation_level=None)
                ) as slim_conn:
                    slim_conn.execute("PRAGMA journal_mode=DELETE")
                    if slim_conn.execute(
                        "SELECT 1 FROM sqlite_master WHERE name='memories_fts'"
                    ).fetchone():
                        slim_conn.execute("DELETE FROM memories_fts")
                        slim_conn.execute("INSERT INTO memories_fts(memories_fts) VALUES('rebuild')")
                        slim_conn.execute("VACUUM")
                    integrity = slim_conn.execute("PRAGMA integrity_check").fetchone()[0]
                    if integrity != "ok":
                        raise sqlite3.DatabaseError("backup integrity check failed: " + str(integrity))
                for name in directories:
                    source = self.memory_home / name
                    if source.exists():
                        def ignore(folder: str, names: list[str]) -> set[str]:
                            return {item for item in names if item.endswith(".lock") or
                                    (Path(folder) == self.memory_home / "sync" and item == "logs")}
                        shutil.copytree(source, dest_path / name, symlinks=True, ignore=ignore)
                config = self.memory_home / "config.json"
                if config.is_file():
                    shutil.copy2(config, dest_path / "config.json")
                for name, target in (("MEMORY.md", "knowledge_base/memory.md"),
                                     ("rollout_summaries", "rollouts"), ("skills", "runbooks")):
                    (dest_path / name).symlink_to(target)
                manifest = {"created_at": datetime.now(timezone.utc).isoformat(),
                            "label": label or "manual",
                            "fts_slimmed": True,
                            "source": str(self.memory_home), "destination": str(dest_path),
                            "database": "storage/memory.sqlite", "integrity_check": integrity,
                            "directories": list(directories)}
                _atomic_text(dest_path / "backup_manifest.json", self._rules_json(manifest))
                if is_auto and keep_auto >= 0:
                    _prune_auto_backups(self.memory_home / "backups", keep=keep_auto)
                return manifest
            except Exception:
                if existed:
                    for path in dest_path.iterdir():
                        if path.is_dir() and not path.is_symlink():
                            shutil.rmtree(path)
                        else:
                            path.unlink()
                else:
                    shutil.rmtree(dest_path, ignore_errors=True)
                raise

    def restore_backup(self, backup_dir: str | Path, *, keep_auto: int = 10) -> dict[str, Any]:
        source = Path(backup_dir).expanduser().resolve()
        src_db = source / "storage" / "memory.sqlite"
        if not source.is_dir() or not src_db.is_file():
            raise ValueError("invalid backup directory: missing storage/memory.sqlite")
        owned = ("index", "knowledge_base", "rollouts", "notes", "runbooks", "archive", "storage")
        if source == self.memory_home or any(
                source == (self.memory_home / name).resolve() or
                (self.memory_home / name).resolve() in source.parents for name in owned + ("sync",)):
            raise ValueError("backup source cannot be inside live managed directories")
        with self.acquire_all_locks():
            self.memory_home.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.TemporaryDirectory(prefix=".trimemory-restore-", dir=str(self.memory_home.parent)) as tmp_name:
                stage = Path(tmp_name) / "stage"
                stage.mkdir()
                (stage / "storage").mkdir()
                with contextlib.closing(sqlite3.connect(str(src_db), timeout=10.0)) as s_conn:
                    with contextlib.closing(sqlite3.connect(str(stage / "storage" / "memory.sqlite"), timeout=10.0)) as d_conn:
                        s_conn.backup(d_conn)
                        d_conn.execute("PRAGMA journal_mode=WAL")
                        has_fts = d_conn.execute(
                            "SELECT 1 FROM sqlite_master WHERE name='memories_fts'"
                        ).fetchone()
                        has_memories = d_conn.execute(
                            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='memories'"
                        ).fetchone()
                        if has_fts and has_memories:
                            d_conn.execute("DELETE FROM memories_fts")
                            d_conn.execute(
                                "INSERT INTO memories_fts(id,slug,title,tags,workspace,summary,raw_memory) "
                                "SELECT id,slug,title,tags,workspace,summary,"
                                "CASE WHEN substr(ltrim(raw_memory), 1, 1) = '{' THEN '' ELSE raw_memory END "
                                "FROM memories WHERE is_active=1 AND clean_status='active'"
                            )
                            d_conn.execute("INSERT INTO memories_fts(memories_fts) VALUES('rebuild')")
                            d_conn.execute("INSERT INTO memories_fts(memories_fts) VALUES('optimize')")
                            d_conn.commit()
                        if d_conn.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                            raise sqlite3.DatabaseError("backup database failed integrity_check")
                for name in ("index", "knowledge_base", "rollouts", "notes", "runbooks", "archive", "sync"):
                    if (source / name).exists():
                        shutil.copytree(
                            source / name, stage / name, symlinks=True,
                            ignore=lambda folder, names: {n for n in names if n.endswith(".lock") or (Path(folder) == source / "sync" and n == "logs")},
                        )
                    else:
                        (stage / name).mkdir(parents=True, exist_ok=True)
                if (source / "config.json").is_file():
                    shutil.copy2(source / "config.json", stage / "config.json")
                pre_backup = self.memory_home / "backups" / (
                    "pre-restore-" + datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ") + "-" + uuid.uuid4().hex[:8]
                )
                pre_backup.mkdir(parents=True, exist_ok=True)
                sync_old = [p for p in (self.memory_home / "sync").iterdir() if not p.name.endswith(".lock") and p.name != "logs"] if (self.memory_home / "sync").is_dir() else []
                sync_new = [p for p in (stage / "sync").iterdir() if not p.name.endswith(".lock") and p.name != "logs"]
                moved_old: list[str] = []
                moved_new: list[str] = []
                try:
                    for name in owned:
                        cur = self.memory_home / name
                        if cur.exists() or cur.is_symlink():
                            os.replace(cur, pre_backup / name)
                            moved_old.append(name)
                        os.replace(stage / name, cur)
                        moved_new.append(name)
                    (pre_backup / "sync").mkdir(parents=True, exist_ok=True)
                    for p in sync_old:
                        rel_name = "sync/" + p.name
                        os.replace(p, pre_backup / rel_name)
                        moved_old.append(rel_name)
                    for p in sync_new:
                        rel_name = "sync/" + p.name
                        os.replace(p, self.memory_home / rel_name)
                        moved_new.append(rel_name)
                    if (stage / "config.json").is_file():
                        cur_cfg = self.memory_home / "config.json"
                        if cur_cfg.exists():
                            os.replace(cur_cfg, pre_backup / "config.json")
                            moved_old.append("config.json")
                        os.replace(stage / "config.json", cur_cfg)
                        moved_new.append("config.json")
                    self.ensure_layout()
                    self._read_only = False
                    self._init_db()
                    with self._connect() as r_conn:
                        if r_conn.execute(
                            "SELECT 1 FROM sqlite_master WHERE name='memories_fts'"
                        ).fetchone():
                            r_conn.execute("INSERT INTO memories_fts(memories_fts) VALUES('rebuild')")
                            r_conn.commit()
                    state_data = self._state.load()
                    state_data["instruction_sync_pending"] = True
                    self._state._save_locked(state_data)
                except Exception:
                    for name in reversed(moved_new):
                        os.replace(self.memory_home / name, stage / name)
                    for name in reversed(moved_old):
                        os.replace(pre_backup / name, self.memory_home / name)
                    raise
            if keep_auto >= 0:
                _prune_auto_backups(self.memory_home / "backups", keep=max(1, keep_auto))
            return {"restored_from": str(source), "pre_restore_backup": str(pre_backup), "stats": self.stats()}

    def stats(self) -> dict[str, Any]:
        cold_cutoff = int(time.time()) - 30 * 86400
        with self._connect() as conn:
            category = dict(conn.execute("SELECT category,count(*) FROM memories GROUP BY category").fetchall())
            source = dict(conn.execute("SELECT source_agent,count(*) FROM memories GROUP BY source_agent").fetchall())
            active = conn.execute("SELECT count(*) FROM memories WHERE is_active=1 AND clean_status='active'").fetchone()[0]
            total = conn.execute("SELECT count(*) FROM memories").fetchone()[0]
            fts = conn.execute("SELECT count(*) FROM memories_fts").fetchone()[0]
            recalled_count, total_recalls = conn.execute(
                "SELECT count(*), COALESCE(sum(recall_count), 0) FROM memories "
                "WHERE is_active=1 AND clean_status='active' AND recall_count>0"
            ).fetchone()
            cold_l2 = conn.execute(
                "SELECT count(*) FROM memories WHERE is_active=1 AND clean_status='active' "
                "AND category IN ('rollout','troubleshooting','note','runbook') "
                "AND recall_count=0 AND created_at>0 AND created_at<?",
                (cold_cutoff,),
            ).fetchone()[0]
        return {
            "category": category,
            "source_agent": source,
            "active_count": active,
            "archived_count": total - active,
            "fts_count": fts,
            "dirty_count": self.count_dirty_records(),
            "recalled_count": int(recalled_count or 0),
            "total_recalls": int(total_recalls or 0),
            "cold_l2_count": int(cold_l2 or 0),
        }

    @staticmethod
    def _canon_rel_file(rel: str) -> str:
        clean = (rel or "").strip()
        if clean.startswith("skills/"):
            return "runbooks/" + clean[len("skills/"):]
        if clean.startswith("rollout_summaries/"):
            return "rollouts/" + clean[len("rollout_summaries/"):]
        return clean

    def audit_hierarchy(
        self,
        *,
        group_char_warn: int = 4000,
        cold_days: int = 30,
        hot_recall_threshold: int = 3,
        _consolidation_locked: bool = False,
    ) -> dict[str, Any]:
        l1_text = self.read_l1_handbook()
        l1_meta, _ = _parse_markdown(l1_text)
        statuses = _get_task_group_meta(l1_meta)
        if not isinstance(statuses, dict):
            statuses = {}
        groups = parse_l1_groups(l1_text, statuses)
        active_groups = [g for g in groups if g.is_active]
        active_group_titles = {g.title.casefold(): g.title for g in active_groups}

        with self._connect() as conn:
            all_rows = [self._row(r) for r in conn.execute("SELECT * FROM memories ORDER BY updated_at DESC, id")]

        active_by_id: dict[str, MemoryRecord] = {}
        active_by_slug: dict[str, list[MemoryRecord]] = {}
        records_by_file: dict[str, list[MemoryRecord]] = {}
        inactive_by_token: dict[str, list[MemoryRecord]] = {}

        for rec in all_rows:
            is_live = bool(rec.is_active == 1 and rec.clean_status == "active")
            cfile = self._canon_rel_file(rec.source_file or "")
            if cfile:
                records_by_file.setdefault(cfile, []).append(rec)
            if is_live:
                active_by_id[rec.id] = rec
                active_by_slug.setdefault(rec.slug, []).append(rec)
            else:
                for tok in (rec.id, rec.slug, cfile, rec.source_file or ""):
                    if tok:
                        inactive_by_token.setdefault(tok, []).append(rec)

        l0_views = (
            {v: self.read_l0_summary(v) for v in ("shared", "agy", "codex")}
            if _consolidation_locked
            else self.read_l0_views()
        )
        dangling_l0_groups: list[dict[str, str]] = []
        dangling_l0_files: list[dict[str, str]] = []
        l0_linked_files: set[str] = set()
        seen_l0_grp: set[tuple[str, str]] = set()
        seen_l0_file: set[tuple[str, str]] = set()

        for view_name, text in l0_views.items():
            if not text.strip():
                continue
            for gm in L0_GROUP_REF_RE.finditer(text):
                g_title = gm.group(1).strip()
                if g_title.casefold() not in active_group_titles:
                    key = (view_name, g_title.casefold())
                    if key not in seen_l0_grp:
                        seen_l0_grp.add(key)
                        dangling_l0_groups.append({"view": view_name, "target": g_title})
            for fm in L0_FILE_REF_RE.finditer(text):
                rel = fm.group(1).strip()
                canon = self._canon_rel_file(rel)
                l0_linked_files.add(rel)
                l0_linked_files.add(canon)
                exists = (self.memory_home / rel).is_file() or (self.memory_home / canon).is_file()
                if not exists:
                    key = (view_name, canon)
                    if key not in seen_l0_file:
                        seen_l0_file.add(key)
                        dangling_l0_files.append({"view": view_name, "path": rel})

        dangling_l1_refs: list[dict[str, Any]] = []
        groups_missing_ref_section: list[str] = []
        bloated_groups: list[dict[str, Any]] = []
        l1_linked_tokens: set[str] = set(l0_linked_files)

        l0_shared_text = l0_views.get("shared") or ""
        ws_hints = parse_l0_workspace_group_hints(l0_shared_text)
        app_hints = parse_l0_applicability_hints(l0_shared_text)
        for rec in all_rows:
            if rec.category == "task_group":
                g_key = rec.title.casefold()
                if rec.workspace:
                    bucket = ws_hints.setdefault(g_key, [])
                    norm_ws = norm_workspace(rec.workspace)
                    if norm_ws and norm_ws not in bucket:
                        bucket.insert(0, norm_ws)
                if rec.applicability in ("agy_only", "codex_only", "universal"):
                    app_hints.setdefault(g_key, rec.applicability)

        for grp in active_groups:
            if not grp.has_ref_section:
                groups_missing_ref_section.append(grp.title)
            narrative_len = len(grp.narrative_body)
            if narrative_len > group_char_warn:
                bloated_groups.append({
                    "title": grp.title,
                    "narrative_chars": narrative_len,
                    "linked_l2_count": len(grp.ref_items),
                })
            g_key = grp.title.casefold()
            eff_group_app = grp.applicability or app_hints.get(g_key, "") or "universal"
            group_workspaces: list[str] = []
            if grp.workspace:
                gw = norm_workspace(grp.workspace)
                if gw:
                    group_workspaces.append(gw)
            for h_ws in ws_hints.get(g_key, []):
                nw = norm_workspace(h_ws)
                if nw and nw not in group_workspaces:
                    group_workspaces.append(nw)
            for item in grp.ref_items:
                auth_tok = item.authoritative_token
                if item.is_file:
                    l1_linked_tokens.add(auth_tok)
                    l1_linked_tokens.add(self._canon_rel_file(auth_tok))
                    canon = self._canon_rel_file(item.primary)
                    file_ok = (self.memory_home / item.primary).is_file() or (self.memory_home / canon).is_file()
                    file_recs = records_by_file.get(canon, [])
                    if not file_ok:
                        dangling_l1_refs.append({
                            "group": grp.title,
                            "ref": item.render(),
                            "auth_token": auth_tok,
                            "tokens": list(item.tokens),
                            "reason": "missing_file",
                        })
                    elif file_recs and not any(r.is_active == 1 and r.clean_status == "active" for r in file_recs):
                        dangling_l1_refs.append({
                            "group": grp.title,
                            "ref": item.render(),
                            "auth_token": auth_tok,
                            "tokens": list(item.tokens),
                            "reason": "inactive_record",
                        })
                else:
                    lookup = item.authoritative_token
                    if lookup in active_by_id:
                        l1_linked_tokens.add(auth_tok)
                        l1_linked_tokens.add(self._canon_rel_file(auth_tok))
                    elif not item.secondary and lookup in active_by_slug:
                        slug_cands = active_by_slug[lookup]
                        ws_matched = [
                            rec for rec in slug_cands
                            if not group_workspaces
                            or not (rec.workspace or "").strip()
                            or any(workspaces_overlap(g_ws, rec.workspace) for g_ws in group_workspaces)
                        ]
                        compat_cands = [
                            rec for rec in ws_matched
                            if applicability_compatible(rec.applicability, eff_group_app)
                        ]
                        if len(compat_cands) == 1:
                            l1_linked_tokens.add(auth_tok)
                            l1_linked_tokens.add(self._canon_rel_file(auth_tok))
                            l1_linked_tokens.add(compat_cands[0].id)
                        else:
                            if len(compat_cands) > 1:
                                reason = "ambiguous_slug"
                            elif not ws_matched:
                                reason = "workspace_mismatch"
                            else:
                                reason = "applicability_mismatch"
                            dangling_l1_refs.append({
                                "group": grp.title,
                                "ref": item.render(),
                                "auth_token": auth_tok,
                                "tokens": list(item.tokens),
                                "reason": reason,
                            })
                    else:
                        reason = "inactive_record" if lookup in inactive_by_token else "unknown_ref"
                        dangling_l1_refs.append({
                            "group": grp.title,
                            "ref": item.render(),
                            "auth_token": auth_tok,
                            "tokens": list(item.tokens),
                            "reason": reason,
                        })
        orphan_records: list[dict[str, Any]] = []
        search_only_orphans: list[dict[str, Any]] = []
        attachable_unscoped_records: list[dict[str, Any]] = []
        unscoped_unlinked_count = 0
        for rec in all_rows:
            if not (rec.is_active == 1 and rec.clean_status == "active") or rec.consolidated_at is None:
                continue
            if rec.category not in ("rollout", "troubleshooting", "note", "runbook"):
                continue
            cfile = self._canon_rel_file(rec.source_file or "")
            rec_tokens = {tok for tok in (rec.id, rec.source_file or "", cfile) if tok}
            if rec.slug and len(active_by_slug.get(rec.slug, [])) == 1:
                rec_tokens.add(rec.slug)
            if rec_tokens & l1_linked_tokens:
                continue
            if not (rec.workspace or "").strip():
                unscoped_unlinked_count += 1
                unscoped_group, u_best, u_runner = self._resolve_unscoped_group(
                    rec, active_groups, ws_hints, app_hints
                )
                unscoped_item: dict[str, Any] = {
                    "id": rec.id,
                    "slug": rec.slug,
                    "category": rec.category,
                    "title": rec.title,
                    "workspace": "",
                    "source_file": rec.source_file,
                    "suggested_group": unscoped_group,
                }
                if unscoped_group:
                    unscoped_item["topic_score"] = u_best
                    unscoped_item["runner_up_score"] = u_runner
                    attachable_unscoped_records.append(unscoped_item)
                search_only_orphans.append(unscoped_item)
                continue
            suggested = match_task_group_for_auto_attach(rec, active_groups, ws_hints, app_hints)
            orphan = {
                "id": rec.id,
                "slug": rec.slug,
                "category": rec.category,
                "title": rec.title,
                "workspace": rec.workspace,
                "source_file": rec.source_file,
                "suggested_group": suggested,
            }
            if not suggested:
                workspace_group = match_task_group_for_record(rec, active_groups, ws_hints, app_hints)
                if workspace_group:
                    orphan.update(workspace_group_hint=workspace_group, skip_reason="topic_mismatch")
            orphan_records.append(orphan)
            if not suggested:
                search_only_orphans.append(orphan)

        cold_cutoff = int(time.time()) - max(1, cold_days) * 86400
        live_l2 = [
            r for r in all_rows
            if r.is_active == 1 and r.clean_status == "active"
            and r.category in ("rollout", "troubleshooting", "note", "runbook")
        ]

        def _is_rec_linked(r: MemoryRecord) -> bool:
            cf = self._canon_rel_file(r.source_file or "")
            rtoks = {tok for tok in (r.id, r.source_file or "", cf) if tok}
            if r.slug and len(active_by_slug.get(r.slug, [])) == 1:
                rtoks.add(r.slug)
            return bool(rtoks & l1_linked_tokens)

        cold_recs = [r for r in live_l2 if r.recall_count == 0 and 0 < r.created_at < cold_cutoff]
        cold_l2_ids = [r.id for r in cold_recs]
        cold_l2_count = len(cold_l2_ids)
        cold_l2_records = [
            {
                "id": r.id,
                "slug": r.slug,
                "category": r.category,
                "title": r.title,
                "workspace": r.workspace,
                "created_at": r.created_at,
                "source_file": r.source_file,
                "linked": _is_rec_linked(r),
            }
            for r in sorted(cold_recs, key=lambda x: (x.created_at, x.id))
        ]
        unlinked_cold_l2_count = sum(1 for item in cold_l2_records if not item["linked"])

        sorted_hot_l2 = [
            r for r in sorted(live_l2, key=lambda x: (x.recall_count, x.last_recalled_at or 0, x.updated_at), reverse=True)
            if r.recall_count >= hot_recall_threshold
        ]
        all_hot_unpromoted_recs = [r for r in sorted_hot_l2 if r.category != "runbook"]
        hot_unpromoted_total = len(all_hot_unpromoted_recs)

        def _hot_dict(r: MemoryRecord) -> dict[str, Any]:
            return {
                "id": r.id,
                "slug": r.slug,
                "category": r.category,
                "title": r.title,
                "recall_count": r.recall_count,
                "last_recalled_at": r.last_recalled_at,
                "source_file": r.source_file,
            }

        hot_unpromoted = [_hot_dict(r) for r in all_hot_unpromoted_recs[:15]]
        hot_unlinked = [_hot_dict(r) for r in sorted_hot_l2 if not _is_rec_linked(r)]
        hot_runbook_candidates = [_hot_dict(r) for r in all_hot_unpromoted_recs if _is_rec_linked(r)][:20]

        top_recalled = [
            _hot_dict(r)
            for r in sorted(
                [x for x in all_rows if x.is_active == 1 and x.clean_status == "active" and x.recall_count > 0],
                key=lambda x: (x.recall_count, x.last_recalled_at or 0, x.updated_at),
                reverse=True,
            )[:10]
        ]

        stale_host_paths, stale_temporal_notes = self._scan_host_and_temporal_drift(
            l0_shared_text, l1_text, active_groups, cold_days=cold_days
        )
        near_duplicate_l0_rules = find_near_duplicate_l0_rules(l0_views)

        attachable_count = sum(1 for item in orphan_records if item.get("suggested_group"))
        healthy = not (dangling_l0_groups or dangling_l0_files or dangling_l1_refs or groups_missing_ref_section or attachable_count)
        return {
            "healthy": healthy,
            "active_task_groups": len(active_groups),
            "dangling_l0_groups": dangling_l0_groups,
            "dangling_l0_files": dangling_l0_files,
            "dangling_l1_refs": dangling_l1_refs,
            "groups_missing_ref_section": groups_missing_ref_section,
            "orphan_project_count": len(orphan_records),
            "attachable_orphan_count": attachable_count,
            "orphan_records": orphan_records[:50],
            "unscoped_unlinked_count": unscoped_unlinked_count,
            "attachable_unscoped_count": len(attachable_unscoped_records),
            "attachable_unscoped_records": attachable_unscoped_records[:50],
            "search_only_orphan_count": len(search_only_orphans),
            "search_only_orphan_records": search_only_orphans,
            "bloated_groups": bloated_groups,
            "hot_unpromoted": hot_unpromoted,
            "hot_unpromoted_total": hot_unpromoted_total,
            "hot_unlinked": hot_unlinked,
            "hot_runbook_candidates": hot_runbook_candidates,
            "top_recalled": top_recalled,
            "cold_l2_count": cold_l2_count,
            "unlinked_cold_l2_count": unlinked_cold_l2_count,
            "cold_l2_ids": cold_l2_ids,
            "cold_l2_records": cold_l2_records[:100],
            "near_duplicate_l0_rules": near_duplicate_l0_rules,
            "stale_host_paths": stale_host_paths,
            "stale_temporal_notes": stale_temporal_notes,
        }

    @staticmethod
    def _fallback_unscoped_match(
        record: MemoryRecord,
        active_groups: list[Any],
        ws_hints: dict[str, list[str]],
        app_hints: dict[str, str],
    ) -> tuple[str | None, int, int]:
        from .. import hierarchy as _hier
        noise_words = {"多实例", "双账号", "机制", "清理", "优化", "排查", "方案", "支持"}
        rec_raw_toks = _hier._topic_tokens(
            record.slug, record.title, *record.tags, _hier._ref_topic_stem(record.source_file or "")
        ) - noise_words
        if not rec_raw_toks:
            return None, 0, 0
        scores: list[tuple[int, Any]] = []
        for group in active_groups:
            workspaces = [group.workspace, *ws_hints.get(group.title.casefold(), [])]
            dom_toks = _hier._topic_tokens(
                group.title,
                *(Path(ws).name for ws in workspaces if ws),
                *(_hier._ref_topic_stem(item.primary) for item in group.ref_items),
            ) - noise_words
            overlap = sorted(rec_raw_toks & dom_toks, key=len, reverse=True)
            kept_cjk: list[str] = []
            score = 0
            for tok in overlap:
                if re.fullmatch(r"[\u4e00-\u9fff]+", tok):
                    if any(tok != longer and tok in longer for longer in kept_cjk):
                        continue
                    kept_cjk.append(tok)
                    score += 1
                else:
                    score += 2 if len(tok) >= 4 else 1
            scores.append((score, group))
        scores.sort(key=lambda item: item[0], reverse=True)
        best_score = scores[0][0] if scores else 0
        runner_up = scores[1][0] if len(scores) > 1 else 0
        if best_score < 4 or (best_score - runner_up) < 2:
            return None, best_score, runner_up
        top_groups = [grp for sc, grp in scores if sc == best_score]
        if len(top_groups) != 1:
            return None, best_score, runner_up
        chosen = top_groups[0]
        eff_app = chosen.applicability or app_hints.get(chosen.title.casefold(), "") or "universal"
        if not applicability_compatible(record.applicability, eff_app):
            return None, best_score, runner_up
        return chosen.title, best_score, runner_up

    def _resolve_unscoped_group(
        self,
        record: MemoryRecord,
        active_groups: list[Any],
        ws_hints: dict[str, list[str]],
        app_hints: dict[str, str],
    ) -> tuple[str | None, int, int]:
        from .. import hierarchy as _hier
        fn = getattr(_hier, "match_unscoped_task_group", None)
        if callable(fn):
            params = list(inspect.signature(fn).parameters.values())
            positional_count = sum(
                1 for p in params if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
            )
            has_varargs = any(p.kind == inspect.Parameter.VAR_POSITIONAL for p in params)
            kwargs: dict[str, Any] = {}
            param_names = {p.name for p in params}
            if "l0_ws_hints" in param_names:
                kwargs["l0_ws_hints"] = ws_hints
            if "l0_app_hints" in param_names:
                kwargs["l0_app_hints"] = app_hints
            if kwargs or positional_count <= 2 and not has_varargs:
                res = fn(record, active_groups, **kwargs)
            else:
                res = fn(record, active_groups, ws_hints, app_hints)
            if isinstance(res, tuple) and len(res) >= 3:
                return res[0], int(res[1] or 0), int(res[2] or 0)
            if isinstance(res, str) or res is None:
                return res, 0, 0
        return self._fallback_unscoped_match(record, active_groups, ws_hints, app_hints)

    @staticmethod
    def _scan_host_and_temporal_drift(
        l0_text: str,
        l1_text: str,
        active_groups: list[Any],
        *,
        cold_days: int = 30,
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        backtick_path_re = re.compile(
            r"`((?:~/|/(?:Users/[^/`\r\n]+/|Applications/|opt/(?:homebrew|local)/|Library/))[^`\r\n]+?)`"
        )
        path_re = re.compile(
            r"(?<![A-Za-z0-9_:/.-])"
            r"((?:~/[^\s`'\"()>\],;，；：:]+|"
            r"/Users/[^/\s`'\"()>\],;，；：:]+/[^\s`'\"()>\],;，；：:]+|"
            r"/Applications/[^\s`'\"()>\],;，；：:]+|"
            r"/opt/(?:homebrew|local)/[^\s`'\"()>\],;，；：:]+|"
            r"/Library/[^\s`'\"()>\],;，；：:]+))"
        )
        negated_after_re = re.compile(
            r"^[\s`'\"）)》】]*?(?:并?不存在|已(?:于\s*20\d\d-\d\d-\d\d\s*)?(?:移除|删除|清理|卸载|停用|废弃|重命名|改名|迁移)|不再(?:存在|使用|保留)|尚未(?:创建|安装))"
        )
        negated_before_re = re.compile(
            r"(?:原(?:先|来|路径|目录|文件|版)?|旧(?:路径|目录|版)?|历史(?:路径|目录)|已(?:移除|删除|清理|停用|卸载|废弃)|移除(?:了|掉)?|删除(?:了|掉)?|清理(?:了|掉)?|不存在(?:的)?|迁移自)[\s`'\"（(《【:：]*$"
        )
        pending_re = re.compile(r"(?:尚未修好|待后续实测|待实测|待确认|待验证|待跟进|临时规避)")
        date_re = re.compile(r"((?:19|20)\d{2})[-/.年](\d{1,2})(?:[-/.月](\d{1,2})日?)?")
        now_ts = time.time()
        min_age_sec = max(1, int(cold_days)) * 86400

        stale_paths: list[dict[str, Any]] = []
        seen_paths: set[tuple[str, str]] = set()
        stale_temporal: list[dict[str, Any]] = []

        def _check_path_candidate(
            source: str,
            group_name: str,
            raw_line: str,
            line_no: int,
            raw_cand: str,
            span_start: int,
            span_end: int,
        ) -> None:
            cand = raw_cand.split("#", 1)[0].strip().rstrip(".,;:)]}'\"、，；：）》】")
            if not cand or any(tok in cand for tok in ("<", ">", "...", "*", "$", "{", "}", "?", "|", "\\", ";", "&&")):
                return
            if cand.startswith(("/tmp/", "/var/", "/private/tmp/", "/private/var/", "/content/")):
                return
            if cand in ("~", "~/"):
                return
            before_ctx = raw_line[max(0, span_start - 28) : span_start]
            after_ctx = raw_line[span_end : min(len(raw_line), span_end + 36)]
            if negated_after_re.search(after_ctx) or negated_before_re.search(before_ctx):
                return
            key = (source, cand)
            if key in seen_paths:
                return
            expanded = Path(cand).expanduser()
            try:
                exists = expanded.exists()
            except OSError:
                exists = False
            if not exists:
                seen_paths.add(key)
                stale_paths.append({
                    "source": source,
                    "group": group_name,
                    "line": line_no,
                    "path": cand,
                })

        def _scan_block(source: str, group_name: str, block_text: str, base_line: int) -> None:
            fence: str | None = None
            for offset, raw_line in enumerate(block_text.splitlines()):
                line_no = base_line + offset
                f_m = re.match(r"^ {0,3}(`{3,}|~{3,})", raw_line)
                if fence is not None:
                    if f_m and f_m.group(1)[0] == fence[0] and len(f_m.group(1)) >= len(fence):
                        fence = None
                    continue
                if f_m:
                    fence = f_m.group(1)
                    continue
                covered_spans: list[tuple[int, int]] = []
                for bm in backtick_path_re.finditer(raw_line):
                    inner = bm.group(1).strip()
                    # Skip full shell commands inside backticks (e.g. `~/bin/tool --flag arg`),
                    # while preserving macOS paths with spaces like `/Applications/Antigravity 中文.app`
                    # or `~/Library/Application Support/Foo`.
                    if " --" in inner or " -" in inner or " | " in inner or " > " in inner:
                        covered_spans.append((bm.start(), bm.end()))
                        continue
                    covered_spans.append((bm.start(), bm.end()))
                    _check_path_candidate(
                        source, group_name, raw_line, line_no, inner, bm.start(), bm.end()
                    )
                for pm in path_re.finditer(raw_line):
                    if any(cs <= pm.start() < ce for cs, ce in covered_spans):
                        continue
                    _check_path_candidate(
                        source, group_name, raw_line, line_no, pm.group(1), pm.start(), pm.end()
                    )
                if pending_re.search(raw_line):
                    dm = date_re.search(raw_line)
                    if dm:
                        yr, mo = int(dm.group(1)), int(dm.group(2))
                        dy = int(dm.group(3) or 1)
                        try:
                            dt_ts = datetime(yr, mo, dy, tzinfo=timezone.utc).timestamp()
                        except ValueError:
                            dt_ts = now_ts
                        if (now_ts - dt_ts) >= min_age_sec:
                            stale_temporal.append({
                                "source": source,
                                "group": group_name,
                                "line": line_no,
                                "date": dm.group(0),
                                "age_days": int((now_ts - dt_ts) // 86400),
                                "excerpt": raw_line.strip()[:180],
                            })

        if l0_text.strip():
            _scan_block("L0", "", l0_text, 1)
        for grp in active_groups:
            start_ln = l1_text.count("\n", 0, grp.start) + 1
            _scan_block("L1", grp.title, l1_text[grp.start:grp.end], start_ln)
        return stale_paths, stale_temporal

    def repair_hierarchy_links(self, *, include_unscoped: bool = False) -> dict[str, Any]:
        with self._state.lock("storage", timeout=30), self._state.lock("consolidation", timeout=30):
            old_l1 = self.read_l1_handbook()
            if not old_l1.strip():
                return {
                    "changed": False,
                    "removed_dangling": [],
                    "repointed": [],
                    "attached_orphans": [],
                    "attached_unscoped": [],
                }
            audit = self.audit_hierarchy(_consolidation_locked=True)
            l1_meta, _ = _parse_markdown(old_l1)
            statuses = _get_task_group_meta(l1_meta)
            if not isinstance(statuses, dict):
                statuses = {}

            with self._connect() as conn:
                all_rows = [self._row(r) for r in conn.execute("SELECT * FROM memories ORDER BY updated_at DESC, id")]
            live_rows = [r for r in all_rows if r.is_active == 1 and r.clean_status == "active" and r.category != "task_group"]
            inactive_rows = [r for r in all_rows if not (r.is_active == 1 and r.clean_status == "active") and r.category != "task_group"]

            inactive_by_tok: dict[str, list[MemoryRecord]] = {}
            for r in inactive_rows:
                for tok in (r.id, r.slug, self._canon_rel_file(r.source_file or ""), r.source_file or ""):
                    if tok and r not in inactive_by_tok.setdefault(tok, []):
                        inactive_by_tok[tok].append(r)

            def _can_replace(old_rec: MemoryRecord, new_rec: MemoryRecord, *, explicit: bool) -> bool:
                if not applicability_compatible(new_rec.applicability, old_rec.applicability):
                    return False
                if old_rec.applicability == "universal" and new_rec.applicability in ("agy_only", "codex_only"):
                    return False
                old_ws = (old_rec.workspace or "").strip()
                new_ws = (new_rec.workspace or "").strip()
                if not explicit:
                    return bool(old_ws and new_ws and workspaces_overlap(old_ws, new_ws))
                if old_ws and new_ws:
                    return workspaces_overlap(old_ws, new_ws)
                return old_ws == new_ws

            explicit_cands_by_old: dict[str, list[MemoryRecord]] = {}
            implicit_cands_by_old: dict[str, list[MemoryRecord]] = {}
            for cand in [*live_rows, *inactive_rows]:
                try:
                    raw = json.loads(cand.raw_memory)
                except (TypeError, ValueError):
                    raw = None
                sup_slugs = raw.get("superseded_slugs", []) if isinstance(raw, dict) else []
                is_rem = cand.id.startswith("remember-")
                if isinstance(sup_slugs, list):
                    for s in sup_slugs:
                        if not isinstance(s, str) or not s.strip():
                            continue
                        for old_rec in inactive_by_tok.get(s.strip(), []):
                            if old_rec.id != cand.id and _can_replace(old_rec, cand, explicit=is_rem):
                                bucket = explicit_cands_by_old.setdefault(old_rec.id, [])
                                if cand not in bucket:
                                    bucket.append(cand)
            for live in live_rows:
                for old_rec in inactive_by_tok.get(live.slug, []):
                    if (
                        old_rec.clean_status == "superseded"
                        and old_rec.slug == live.slug
                        and live.updated_at >= old_rec.updated_at
                        and _can_replace(old_rec, live, explicit=False)
                    ):
                        bucket = implicit_cands_by_old.setdefault(old_rec.id, [])
                        if live not in bucket:
                            bucket.append(live)

            live_ids = {r.id for r in live_rows}

            def _resolve_live_replacements(old_id: str) -> list[MemoryRecord]:
                direct = explicit_cands_by_old.get(old_id)
                if not direct:
                    return list(implicit_cands_by_old.get(old_id, []))
                out: list[MemoryRecord] = []
                seen: set[str] = set()
                queue = list(direct)
                while queue:
                    cur = queue.pop(0)
                    if cur.id in seen:
                        continue
                    seen.add(cur.id)
                    if cur.id in live_ids:
                        out.append(cur)
                    else:
                        queue.extend(explicit_cands_by_old.get(cur.id, []))
                return out

            l0_shared = self.read_l0_summary("shared")
            ws_hints = parse_l0_workspace_group_hints(l0_shared)
            app_hints = parse_l0_applicability_hints(l0_shared)
            for rec in all_rows:
                if rec.category == "task_group":
                    g_key = rec.title.casefold()
                    if rec.workspace:
                        bucket = ws_hints.setdefault(g_key, [])
                        if rec.workspace not in bucket:
                            bucket.insert(0, rec.workspace)
                    if rec.applicability in ("agy_only", "codex_only", "universal"):
                        app_hints.setdefault(g_key, rec.applicability)
            pre_groups = {g.title.casefold(): g for g in parse_l1_groups(old_l1, statuses) if g.is_active}

            invalid_by_group: dict[str, set[str]] = {}
            repoint_by_group: dict[str, dict[str, L2RefItem]] = {}
            for d in audit["dangling_l1_refs"]:
                g_title = d["group"]
                g_key = g_title.casefold()
                auth_tok = d.get("auth_token") or (d.get("tokens") or [""])[0]
                if not auth_tok:
                    continue
                invalid_by_group.setdefault(g_title, set()).add(auth_tok)
                grp_obj = pre_groups.get(g_key)
                if not grp_obj:
                    continue
                eff_app = grp_obj.applicability or app_hints.get(g_key, "") or "universal"
                matched_olds = inactive_by_tok.get(auth_tok, [])
                if len(matched_olds) != 1:
                    continue
                old_rec = matched_olds[0]
                cands = _resolve_live_replacements(old_rec.id)
                compat_cands = [c for c in cands if applicability_compatible(c.applicability, eff_app)]
                if len(compat_cands) == 1:
                    repoint_by_group.setdefault(g_key, {})[auth_tok] = render_record_ref_item(compat_cands[0])

            updated_l1, removed, repointed = prune_or_repoint_l1_refs(
                old_l1,
                invalid_by_group=invalid_by_group,
                repoint_by_group=repoint_by_group,
                group_statuses=statuses,
            )

            additions: dict[str, list[L2RefItem]] = {}
            attached: list[dict[str, str]] = []
            attached_unscoped: list[dict[str, str]] = []
            active_slug_counts: dict[str, int] = {}
            for r in live_rows:
                if r.slug:
                    active_slug_counts[r.slug] = active_slug_counts.get(r.slug, 0) + 1
            post_groups = [g for g in parse_l1_groups(updated_l1, statuses) if g.is_active]
            linked_now = {
                tok
                for g in post_groups
                for item in g.ref_items
                for tok in (item.authoritative_token, self._canon_rel_file(item.authoritative_token))
                if tok
            }
            for r in live_rows:
                if r.consolidated_at is None or r.category not in ("rollout", "troubleshooting", "note", "runbook"):
                    continue
                cfile = self._canon_rel_file(r.source_file or "")
                rec_toks = {t for t in (r.id, r.source_file or "", cfile) if t}
                if r.slug and active_slug_counts.get(r.slug, 0) == 1:
                    rec_toks.add(r.slug)
                if rec_toks & linked_now:
                    continue
                has_ws = bool((r.workspace or "").strip())
                if has_ws:
                    target_group = match_task_group_for_auto_attach(r, post_groups, ws_hints, app_hints)
                elif include_unscoped:
                    target_group, _, _ = self._resolve_unscoped_group(r, post_groups, ws_hints, app_hints)
                else:
                    continue
                if not target_group:
                    continue
                ref_item = render_record_ref_item(r)
                additions.setdefault(target_group, []).append(ref_item)
                linked_now.add(ref_item.authoritative_token)
                linked_now.add(r.id)
                att_entry = {"group": target_group, "id": r.id, "ref": ref_item.render()}
                attached.append(att_entry)
                if not has_ws:
                    attached_unscoped.append(att_entry)

            if additions:
                updated_l1 = append_items_to_group_refs(updated_l1, additions)

            if updated_l1 == old_l1:
                return {
                    "changed": False,
                    "removed_dangling": [],
                    "repointed": [],
                    "attached_orphans": [],
                    "attached_unscoped": [],
                }

            backup_dir = self.memory_home / "index/.backups"
            backup_dir.mkdir(parents=True, exist_ok=True)
            backup_path = backup_dir / f"memory.{time.time_ns()}.bak.md"
            _atomic_text(backup_path, old_l1)
            _prune_index_backups(backup_dir, keep=20)
            _atomic_text(self.memory_home / "knowledge_base/memory.md", updated_l1)
            now = int(time.time())
            with self._connect() as conn:
                self._sync_task_groups(conn, updated_l1, now)
                conn.commit()
            return {
                "changed": True,
                "removed_dangling": removed,
                "repointed": repointed,
                "attached_orphans": attached,
                "attached_unscoped": attached_unscoped,
                "backup": str(backup_path),
            }

    def attach_record_to_group(self, record_id_or_slug: str, group_title: str) -> dict[str, Any]:
        """Idempotently attach an active L2 record to a target L1 `# Task Group:` section."""
        clean_group = (group_title or "").strip()
        if not clean_group:
            raise ValueError("group_title must be non-empty")
        with self._state.lock("storage", timeout=30), self._state.lock("consolidation", timeout=30):
            record = self.get_record(record_id_or_slug, bump_recall=False)
            if record is None:
                raise ValueError("memory not found: " + str(record_id_or_slug))
            if not (record.is_active == 1 and record.clean_status == "active") or record.category == "task_group":
                raise ValueError("only active L2 records can be attached to a Task Group")
            old_l1 = self.read_l1_handbook()
            l1_meta, _ = _parse_markdown(old_l1)
            statuses = _get_task_group_meta(l1_meta)
            if not isinstance(statuses, dict):
                statuses = {}
            active_groups = [g for g in parse_l1_groups(old_l1, statuses) if g.is_active]
            target_grp = next((g for g in active_groups if g.title.casefold() == clean_group.casefold()), None)
            if target_grp is None:
                raise ValueError("active Task Group not found: " + clean_group)
            l0_shared = self.read_l0_summary("shared")
            app_hints = parse_l0_applicability_hints(l0_shared)
            eff_app = target_grp.applicability or app_hints.get(target_grp.title.casefold(), "") or "universal"
            if not applicability_compatible(record.applicability, eff_app):
                raise ValueError(
                    f"applicability '{record.applicability}' is incompatible with group '{target_grp.title}' ('{eff_app}')"
                )
            ref_item = render_record_ref_item(record)
            updated_l1 = append_items_to_group_refs(old_l1, {target_grp.title: [ref_item]})
            if updated_l1 == old_l1:
                return {
                    "changed": False,
                    "already_attached": True,
                    "id": record.id,
                    "group": target_grp.title,
                    "ref": ref_item.render(),
                }
            backup_dir = self.memory_home / "index/.backups"
            backup_dir.mkdir(parents=True, exist_ok=True)
            backup_path = backup_dir / f"memory.{time.time_ns()}.bak.md"
            _atomic_text(backup_path, old_l1)
            _prune_index_backups(backup_dir, keep=20)
            _atomic_text(self.memory_home / "knowledge_base/memory.md", updated_l1)
            now = int(time.time())
            with self._connect() as conn:
                self._sync_task_groups(conn, updated_l1, now)
                if record.consolidated_at is None:
                    conn.execute("UPDATE memories SET consolidated_at=? WHERE id=?", (now, record.id))
                conn.commit()
            return {
                "changed": True,
                "already_attached": False,
                "id": record.id,
                "group": target_grp.title,
                "ref": ref_item.render(),
                "backup": str(backup_path),
            }

    def get_consolidation_history(self, *, limit: int = 20, stamp: str | None = None) -> dict[str, Any]:
        """Return recent consolidation state, `.backups/` timeline, and L0/L1 unified diffs."""
        state_file = self.memory_home / "index/consolidation_state.json"
        consolidation: dict[str, Any] = {}
        if state_file.is_file():
            try:
                loaded = json.loads(state_file.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    consolidation = loaded
            except (OSError, UnicodeError, ValueError):
                consolidation = {}

        backup_dir = self.memory_home / "index/.backups"
        sets: dict[str, list[Path]] = {}
        if backup_dir.is_dir():
            for entry in backup_dir.iterdir():
                if not entry.is_file():
                    continue
                st = _index_backup_stamp(entry.name)
                if st is not None:
                    sets.setdefault(st, []).append(entry)

        def _stamp_sort_key(item: tuple[str, list[Path]]) -> tuple[int, int, str, int]:
            st, paths = item
            try:
                max_mtime = max(p.stat().st_mtime_ns for p in paths)
            except OSError:
                max_mtime = 0
            if st.isdigit():
                return (1, int(st), st, max_mtime)
            return (0, 0, st, max_mtime)

        ranked = sorted(sets.items(), key=_stamp_sort_key, reverse=True)

        def _pick_l0_bak(paths: list[Path]) -> Path | None:
            by_name = {p.name: p for p in paths}
            for cand_prefix in ("summary_shared.md.", "memory_summary."):
                hit = next((p for name, p in by_name.items() if name.startswith(cand_prefix)), None)
                if hit is not None:
                    return hit
            return None

        def _pick_l1_bak(paths: list[Path]) -> Path | None:
            return next((p for p in paths if p.name.startswith("memory.") and p.name.endswith(".bak.md")), None)

        snapshots: list[dict[str, Any]] = []
        for st, paths in ranked:
            try:
                max_mtime_ns = max(p.stat().st_mtime_ns for p in paths)
            except OSError:
                max_mtime_ns = 0
            if st.isdigit() and len(st) >= 16:
                epoch_sec = int(st) / 1_000_000_000.0
            else:
                epoch_sec = max_mtime_ns / 1_000_000_000.0 if max_mtime_ns else 0.0
            created_iso = (
                datetime.fromtimestamp(epoch_sec, timezone.utc).isoformat()
                if epoch_sec > 0
                else ""
            )
            l0_p = _pick_l0_bak(paths)
            l1_p = _pick_l1_bak(paths)
            snapshots.append({
                "stamp": st,
                "created_at": created_iso,
                "mtime": int(epoch_sec),
                "files": sorted(p.name for p in paths),
                "has_l0": l0_p is not None,
                "has_l1": l1_p is not None,
            })

        target_stamp = (stamp or "").strip() or (snapshots[0]["stamp"] if snapshots else None)
        l0_diff = ""
        l1_diff = ""
        if target_stamp is not None:
            idx = next((i for i, s in enumerate(snapshots) if s["stamp"] == target_stamp), None)
            if idx is None:
                if stamp:
                    raise ValueError("backup snapshot not found: " + str(stamp))
            else:
                cur_paths = ranked[idx][1]
                l0_before_path = _pick_l0_bak(cur_paths)
                l1_before_path = _pick_l1_bak(cur_paths)
                if l0_before_path is not None:
                    before_l0 = l0_before_path.read_text(encoding="utf-8")
                    after_l0_path: Path | None = None
                    for newer_idx in range(idx - 1, -1, -1):
                        cand_p = _pick_l0_bak(ranked[newer_idx][1])
                        if cand_p is not None:
                            after_l0_path = cand_p
                            break
                    after_l0 = (
                        after_l0_path.read_text(encoding="utf-8")
                        if after_l0_path is not None
                        else self.read_l0_summary("shared")
                    )
                    l0_diff = "".join(
                        difflib.unified_diff(
                            before_l0.splitlines(keepends=True),
                            after_l0.splitlines(keepends=True),
                            fromfile=f"a/index/summary_shared.md@{target_stamp}",
                            tofile="b/index/summary_shared.md",
                        )
                    )
                if l1_before_path is not None:
                    before_l1 = l1_before_path.read_text(encoding="utf-8")
                    after_l1_path: Path | None = None
                    for newer_idx in range(idx - 1, -1, -1):
                        cand_p = _pick_l1_bak(ranked[newer_idx][1])
                        if cand_p is not None:
                            after_l1_path = cand_p
                            break
                    after_l1 = (
                        after_l1_path.read_text(encoding="utf-8")
                        if after_l1_path is not None
                        else self.read_l1_handbook()
                    )
                    l1_diff = "".join(
                        difflib.unified_diff(
                            before_l1.splitlines(keepends=True),
                            after_l1.splitlines(keepends=True),
                            fromfile=f"a/knowledge_base/memory.md@{target_stamp}",
                            tofile="b/knowledge_base/memory.md",
                        )
                    )

        return {
            "consolidation": consolidation,
            "snapshots": snapshots[: max(1, int(limit))],
            "selected_stamp": target_stamp,
            "l0_diff": l0_diff,
            "l1_diff": l1_diff,
        }

    def purge_legacy_noise_and_calibrate(
        self,
        *,
        dry_run: bool = False,
        materialize_linked_sqlite: bool = False,
    ) -> dict[str, Any]:
        """Archive unlinked legacy test/hello-world noise, calibrate note timestamps/headers, and optionally materialize linked SQLite rollouts."""
        lock_ctx = (
            contextlib.nullcontext()
            if dry_run
            else contextlib.ExitStack()
        )
        with lock_ctx as stack:
            if not dry_run and isinstance(stack, contextlib.ExitStack):
                stack.enter_context(self._state.lock("storage", timeout=30))
                stack.enter_context(self._state.lock("consolidation", timeout=30))

            l1_text = self.read_l1_handbook()
            l0_shared = self.read_l0_summary("shared")
            l1_meta, _ = _parse_markdown(l1_text)
            statuses = _get_task_group_meta(l1_meta)
            if not isinstance(statuses, dict):
                statuses = {}
            all_groups = parse_l1_groups(l1_text, statuses)
            referenced_tokens: set[str] = set()
            for fm in L0_FILE_REF_RE.finditer(l0_shared):
                rel = fm.group(1).strip()
                referenced_tokens.add(rel)
                referenced_tokens.add(self._canon_rel_file(rel))
            for grp in all_groups:
                for item in grp.ref_items:
                    for tok in item.tokens:
                        if tok:
                            referenced_tokens.add(tok)
                            referenced_tokens.add(self._canon_rel_file(tok))

            with self._connect() as conn:
                all_rows = [self._row(r) for r in conn.execute("SELECT * FROM memories ORDER BY id")]

            active_slug_counts: dict[str, int] = {}
            for r in all_rows:
                if r.is_active == 1 and r.clean_status == "active" and r.slug:
                    active_slug_counts[r.slug] = active_slug_counts.get(r.slug, 0) + 1

            def _is_referenced_anywhere(rec: MemoryRecord) -> bool:
                cfile = self._canon_rel_file(rec.source_file or "")
                cand_toks = {t for t in (rec.id, rec.slug, rec.source_file or "", cfile) if t}
                if cand_toks & referenced_tokens:
                    return True
                for tok in (rec.id, rec.slug):
                    if tok and len(tok) >= 4 and (tok in l1_text or tok in l0_shared):
                        return True
                return False

            def _is_legacy_noise(rec: MemoryRecord) -> bool:
                slug_low = (rec.slug or "").strip().lower()
                if "memory-governance" in slug_low:
                    return False
                if slug_low.startswith("hello-world-automation"):
                    return True
                if re.search(r"(?:^|[-_])test[-_]response(?:[._-].*|$)", slug_low):
                    return True
                if not (rec.source_file or "").strip():
                    summ = rec.summary or ""
                    if "5-hello-world" in summ and "Hello World" in summ:
                        return True
                return False

            now = int(time.time())
            archived_noise: list[dict[str, str]] = []
            calibrated_timestamps: list[dict[str, Any]] = []
            cleaned_summaries: list[str] = []
            materialized_files: list[dict[str, str]] = []

            sql_updates_ts: list[tuple[int, int, str]] = []
            sql_updates_sum: list[tuple[str, str]] = []
            sql_updates_mat: list[tuple[str, str, str]] = []

            for rec in all_rows:
                is_live = bool(rec.is_active == 1 and rec.clean_status == "active")
                if is_live and rec.category == "rollout" and _is_legacy_noise(rec) and not _is_referenced_anywhere(rec):
                    archived_noise.append({"id": rec.id, "slug": rec.slug, "title": rec.title})
                    if not dry_run:
                        rec.is_active = 0
                        rec.clean_status = "archived"
                        rec.valid_to = now
                        path = self._managed_path(rec.source_file)
                        if path and path.is_file():
                            self._update_status(rec, _storage_locked=True, _consolidation_locked=True)
                        else:
                            with self._connect() as conn:
                                conn.execute(
                                    "UPDATE memories SET is_active=0, clean_status='archived', valid_to=? WHERE id=?",
                                    (now, rec.id),
                                )
                                conn.commit()
                    continue

                if rec.category in ("note", "runbook") and (rec.source_file or "").strip():
                    rel_path = Path(rec.source_file)
                    parsed_ts = _parse_filename_iso_timestamp(rel_path.name) or (
                        _parse_filename_iso_timestamp(rel_path.parent.name) if rec.category == "runbook" else None
                    )
                    if parsed_ts is not None and rec.created_at > parsed_ts + 86400:
                        new_vf = min(rec.valid_from, parsed_ts) if rec.valid_from == rec.created_at else rec.valid_from
                        calibrated_timestamps.append({
                            "id": rec.id,
                            "slug": rec.slug,
                            "old_created_at": rec.created_at,
                            "new_created_at": parsed_ts,
                        })
                        sql_updates_ts.append((parsed_ts, new_vf, rec.id))

                    if _has_unstripped_frontmatter(rec.summary or ""):
                        clean_sum = _strip_frontmatter_summary(rec.summary)
                        if clean_sum and clean_sum != (rec.summary or "").strip():
                            cleaned_summaries.append(rec.id)
                            sql_updates_sum.append((clean_sum, rec.id))

                if (
                    materialize_linked_sqlite
                    and is_live
                    and rec.category == "rollout"
                    and not (rec.source_file or "").strip()
                ):
                    linked_in_l1 = bool(
                        rec.id in referenced_tokens
                        or (rec.slug and active_slug_counts.get(rec.slug, 0) == 1 and rec.slug in referenced_tokens)
                    )
                    if linked_in_l1 or int(rec.recall_count or 0) > 0:
                        ts_prefix = datetime.fromtimestamp(rec.created_at or now, timezone.utc).strftime("%Y-%m-%dT%H-%M-%S")
                        safe_slug = re.sub(r"[^\w.-]+", "-", rec.slug, flags=re.UNICODE).strip(".-")[:80] or "memory"
                        rollouts_dir = self.memory_home / "rollouts"
                        out_path = rollouts_dir / f"{ts_prefix}-{safe_slug}.md"
                        if out_path.exists():
                            out_path = rollouts_dir / f"{ts_prefix}-{safe_slug}-{uuid.uuid5(uuid.NAMESPACE_URL, rec.id).hex[:8]}.md"
                        rel_out = str(out_path.relative_to(self.memory_home))
                        materialized_files.append({"id": rec.id, "slug": rec.slug, "source_file": rel_out})
                        if not dry_run:
                            rollouts_dir.mkdir(parents=True, exist_ok=True)
                            mat_rec = replace(rec, source_file=rel_out)
                            md_text = self._markdown(mat_rec)
                            _atomic_text(out_path, md_text)
                            sha = hashlib.sha256(md_text.encode("utf-8")).hexdigest()
                            sql_updates_mat.append((rel_out, sha, rec.id))

            if not dry_run and (sql_updates_ts or sql_updates_sum or sql_updates_mat):
                with self._connect() as conn:
                    if sql_updates_ts:
                        conn.executemany(
                            "UPDATE memories SET created_at=?, valid_from=? WHERE id=?",
                            sql_updates_ts,
                        )
                    if sql_updates_sum:
                        conn.executemany(
                            "UPDATE memories SET summary=? WHERE id=?",
                            sql_updates_sum,
                        )
                    if sql_updates_mat:
                        conn.executemany(
                            "UPDATE memories SET source_file=?, source_sha256=? WHERE id=?",
                            sql_updates_mat,
                        )
                    conn.commit()

            return {
                "dry_run": bool(dry_run),
                "archived_noise_count": len(archived_noise),
                "archived_noise": archived_noise,
                "calibrated_timestamp_count": len(calibrated_timestamps),
                "calibrated_timestamps": calibrated_timestamps,
                "cleaned_summary_count": len(cleaned_summaries),
                "cleaned_summary_ids": cleaned_summaries,
                "materialized_count": len(materialized_files),
                "materialized_files": materialized_files,
            }

    def archive_cold_records(
        self,
        *,
        min_age_days: int = 90,
        only_unlinked: bool = True,
        dry_run: bool = False,
        record_ids: list[str] | None = None,
    ) -> dict[str, Any]:
        """Safely archive zero-recall aged L2 records (default: unlinked rollout/note/troubleshooting only)."""
        lock_ctx = contextlib.nullcontext() if dry_run else contextlib.ExitStack()
        with lock_ctx as stack:
            if not dry_run and isinstance(stack, contextlib.ExitStack):
                stack.enter_context(self._state.lock("storage", timeout=30))
                stack.enter_context(self._state.lock("consolidation", timeout=30))
            else:
                stack = None
            audit = self.audit_hierarchy(cold_days=max(1, int(min_age_days)), _consolidation_locked=not dry_run)
            l1_text = self.read_l1_handbook()
            l0_shared = self.read_l0_summary("shared")
            l1_meta, _ = _parse_markdown(l1_text)
            statuses = _get_task_group_meta(l1_meta)
            active_groups = [
                g for g in parse_l1_groups(l1_text, statuses if isinstance(statuses, dict) else {})
                if g.is_active
            ]
            ws_hints = parse_l0_workspace_group_hints(l0_shared)
            linked_tokens: set[str] = {
                tok
                for g in active_groups
                for item in g.ref_items
                for tok in (item.authoritative_token, self._canon_rel_file(item.authoritative_token))
                if tok
            }
            for fm in L0_FILE_REF_RE.finditer(l0_shared):
                rel = fm.group(1).strip()
                if rel:
                    linked_tokens.add(rel)
                    linked_tokens.add(self._canon_rel_file(rel))
            groups_by_slug: dict[str, list[Any]] = {}
            for g in active_groups:
                for item in g.ref_items:
                    if not item.is_file and item.authoritative_token:
                        groups_by_slug.setdefault(item.authoritative_token, []).append(g)
            cutoff = int(time.time()) - max(1, int(min_age_days)) * 86400
            requested_ids = {str(x).strip() for x in (record_ids or []) if str(x).strip()}
            with self._connect() as conn:
                all_rows = [self._row(r) for r in conn.execute("SELECT * FROM memories ORDER BY created_at ASC, id")]
            active_slug_counts: dict[str, int] = {}
            for r in all_rows:
                if r.is_active == 1 and r.clean_status == "active" and r.slug:
                    active_slug_counts[r.slug] = active_slug_counts.get(r.slug, 0) + 1

            candidates: list[dict[str, Any]] = []
            skipped_protected: list[dict[str, str]] = []
            for rec in all_rows:
                if not (rec.is_active == 1 and rec.clean_status == "active"):
                    continue
                if requested_ids and rec.id not in requested_ids:
                    continue
                if rec.category not in ("rollout", "troubleshooting", "note"):
                    if requested_ids:
                        skipped_protected.append({"id": rec.id, "reason": "protected_category:" + rec.category})
                    continue
                if rec.recall_count > 0 or not (0 < rec.created_at < cutoff):
                    if requested_ids:
                        skipped_protected.append({"id": rec.id, "reason": "not_cold"})
                    continue
                cfile = self._canon_rel_file(rec.source_file or "")
                rec_toks = {t for t in (rec.id, rec.source_file or "", cfile) if t}
                if rec.slug and active_slug_counts.get(rec.slug, 0) == 1:
                    rec_toks.add(rec.slug)
                is_linked = bool(rec_toks & linked_tokens)
                if not is_linked and rec.slug and rec.slug in groups_by_slug and (rec.workspace or "").strip():
                    for g in groups_by_slug[rec.slug]:
                        g_workspaces = [w for w in [g.workspace, *ws_hints.get(g.title.casefold(), [])] if w]
                        if any(workspaces_overlap(rec.workspace, gw) for gw in g_workspaces):
                            is_linked = True
                            break
                if only_unlinked and is_linked:
                    if requested_ids:
                        skipped_protected.append({"id": rec.id, "reason": "linked_in_l1"})
                    continue
                candidates.append({
                    "id": rec.id,
                    "slug": rec.slug,
                    "category": rec.category,
                    "title": rec.title,
                    "created_at": rec.created_at,
                    "source_file": rec.source_file,
                    "linked": is_linked,
                })
                if not dry_run:
                    self.archive_record(
                        rec.id,
                        active=False,
                        _storage_locked=True,
                        _consolidation_locked=True,
                    )

            return {
                "dry_run": bool(dry_run),
                "min_age_days": max(1, int(min_age_days)),
                "only_unlinked": bool(only_unlinked),
                "total_cold_in_window": int(audit.get("cold_l2_count", 0)),
                "archived_count": len(candidates),
                "archived": candidates,
                "skipped_protected": skipped_protected,
            }
