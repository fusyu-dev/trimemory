from __future__ import annotations

import json
import re
import sqlite3
from typing import Any

from ..models import MemoryRecord
from .markdown_io import _parse_markdown_headings


_CJK_BOUNDARY_RE = re.compile(r"[\u4e00-\u9fff]+|[^\u4e00-\u9fff\s]+")
_CJK_CONNECTOR_RE = re.compile(r"[的与和及跟或]+")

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
_CJK_SYNONYM_KEYS = tuple(
    sorted(
        (k for k in _SYNONYM_MAP if re.search(r"[\u4e00-\u9fff]", k) and len(k) >= 2),
        key=len,
        reverse=True,
    )
)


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


class SearchMixin:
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


__all__ = [
    "SearchMixin",
    "_CJK_BOUNDARY_RE",
    "_CJK_CONNECTOR_RE",
    "_CJK_SYNONYM_KEYS",
    "_SYNONYM_GROUPS",
    "_SYNONYM_MAP",
    "_best_dense_snippet",
    "_build_synonym_map",
    "_expand_token_synonyms",
    "_segment_search_tokens",
]
