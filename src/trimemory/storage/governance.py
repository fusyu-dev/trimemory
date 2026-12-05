from __future__ import annotations

import contextlib
import hashlib
import inspect
import json
import re
import uuid
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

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
    workspaces_overlap,
)
from ..models import MemoryRecord
from ..rules import find_near_duplicate_l0_rules
from .markdown_io import (
    _get_task_group_meta,
    _has_unstripped_frontmatter,
    _parse_filename_iso_timestamp,
    _parse_markdown,
    _prune_index_backups,
    _strip_frontmatter_summary,
)


def _engine_mod() -> Any:
    from . import engine
    return engine


class GovernanceMixin:
    def audit_hierarchy(
        self,
        *,
        group_char_warn: int = 4000,
        cold_days: int = 30,
        hot_recall_threshold: int = 3,
        _consolidation_locked: bool = False,
    ) -> dict[str, Any]:
        eng = _engine_mod()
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

        cold_cutoff = int(eng.time.time()) - max(1, cold_days) * 86400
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
        eng = _engine_mod()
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
        now_ts = eng.time.time()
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
        eng = _engine_mod()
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
            backup_path = backup_dir / f"memory.{eng.time.time_ns()}.bak.md"
            eng._atomic_text(backup_path, old_l1)
            _prune_index_backups(backup_dir, keep=20)
            eng._atomic_text(self.memory_home / "knowledge_base/memory.md", updated_l1)
            now = int(eng.time.time())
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
        eng = _engine_mod()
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
            backup_path = backup_dir / f"memory.{eng.time.time_ns()}.bak.md"
            eng._atomic_text(backup_path, old_l1)
            _prune_index_backups(backup_dir, keep=20)
            eng._atomic_text(self.memory_home / "knowledge_base/memory.md", updated_l1)
            now = int(eng.time.time())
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

    def purge_legacy_noise_and_calibrate(
        self,
        *,
        dry_run: bool = False,
        materialize_linked_sqlite: bool = False,
    ) -> dict[str, Any]:
        """Archive unlinked legacy test/hello-world noise, calibrate note timestamps/headers, and optionally materialize linked SQLite rollouts."""
        eng = _engine_mod()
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

            now = int(eng.time.time())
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
                            eng._atomic_text(out_path, md_text)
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
        eng = _engine_mod()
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
            cutoff = int(eng.time.time()) - max(1, int(min_age_days)) * 86400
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


__all__ = ["GovernanceMixin"]
