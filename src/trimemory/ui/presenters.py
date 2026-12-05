from __future__ import annotations

import difflib
import json
from pathlib import Path
import re
from typing import Any

from ..models import MemoryRecord
from ..sync_targets import (
    DEFAULT_MAX_TARGET_FILE_BYTES,
    build_managed_block,
    infer_target_view,
    sync_instruction_targets,
)
from .record_ops import _record_json


def _compute_sync_budgets(engine: Any, home: Path, cfg: Any) -> list[dict[str, Any]]:
    targets = list(getattr(cfg, "instruction_targets", None) or [])
    if not targets:
        return []
    tv = getattr(cfg, "target_views", None) or {}
    raw_items = sync_instruction_targets(
        l0_summary=engine.read_l0_summary(),
        l0_by_view=engine.read_l0_views(),
        targets=targets,
        memory_home=home,
        dry_run=True,
        target_views=tv,
    )
    budgets: list[dict[str, Any]] = []
    for item in raw_items:
        max_bytes = int(item.get("max_bytes") or DEFAULT_MAX_TARGET_FILE_BYTES)
        expanded = int(item.get("expanded_bytes") or item.get("bytes") or 0)
        ratio = item.get("usage_ratio")
        if ratio is None:
            ratio = round(expanded / max_bytes, 4) if max_bytes > 0 else 0.0
        budgets.append({
            "target": item.get("target", ""),
            "view": infer_target_view(str(item.get("target") or ""), tv),
            "bytes": int(item.get("bytes") or 0),
            "expanded_bytes": expanded,
            "max_bytes": max_bytes,
            "usage_ratio": float(ratio),
            "compacted": bool(item.get("compacted", False)),
            "status": item.get("status", "unknown"),
            **({"error": item["error"]} if item.get("error") else {}),
        })
    return budgets


def _read_last_runs(state: Any, home: Path) -> dict[str, list[dict[str, Any]]]:
    getter = getattr(state, "get_last_runs", None)
    if callable(getter):
        data = getter()
        if isinstance(data, dict):
            return {
                "scan": list(data.get("scan") or []),
                "consolidate": list(data.get("consolidate") or []),
            }
    runs_path = home / "sync" / "last_runs.json"
    if runs_path.is_file():
        try:
            raw = json.loads(runs_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                return {
                    "scan": list(raw.get("scan") or []),
                    "consolidate": list(raw.get("consolidate") or []),
                }
        except Exception:
            pass
    return {"scan": [], "consolidate": []}


def _extract_backup_stamp(filename: str) -> str | None:
    from ..storage.engine import _index_backup_stamp
    return _index_backup_stamp(filename)


def _stamp_to_unix_sec(stamp: str, fallback_mtime: float = 0.0) -> int:
    if stamp.isdigit():
        val = int(stamp)
        if len(stamp) >= 16:
            return val // 1_000_000_000
        if len(stamp) >= 13:
            return val // 1_000
        return val
    return int(fallback_mtime)


def _diff_stats(diff_text: str) -> dict[str, int]:
    added = 0
    removed = 0
    for line in (diff_text or "").splitlines():
        if line.startswith("+++") or line.startswith("---"):
            continue
        if line.startswith("+"):
            added += 1
        elif line.startswith("-"):
            removed += 1
    return {"added": added, "removed": removed}


def _read_backup_set_texts(paths: list[Path]) -> tuple[str | None, str | None]:
    by_name = {p.name: p for p in paths}
    l0_text: str | None = None
    l1_text: str | None = None
    for p in paths:
        if p.name.startswith("summary_shared.md.") and p.name.endswith(".bak"):
            l0_text = p.read_text(encoding="utf-8", errors="replace")
            break
    if l0_text is None:
        for name, p in by_name.items():
            if name.startswith("memory_summary.") and name.endswith(".bak.md"):
                l0_text = p.read_text(encoding="utf-8", errors="replace")
                break
    for name, p in by_name.items():
        if name.startswith("memory.") and name.endswith(".bak.md"):
            l1_text = p.read_text(encoding="utf-8", errors="replace")
            break
    return l0_text, l1_text


def _build_history_payload(
    engine: Any,
    home: Path,
    *,
    limit: int = 20,
    stamp: str | None = None,
) -> dict[str, Any]:
    cstate_path = home / "index" / "consolidation_state.json"
    cstate: dict[str, Any] = {}
    if cstate_path.is_file():
        try:
            loaded = json.loads(cstate_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                cstate = loaded
        except Exception:
            cstate = {}

    backup_dir = home / "index" / ".backups"
    grouped: dict[str, list[Path]] = {}
    if backup_dir.is_dir():
        for entry in backup_dir.iterdir():
            if not entry.is_file() or entry.is_symlink():
                continue
            st = _extract_backup_stamp(entry.name)
            if st:
                grouped.setdefault(st, []).append(entry)

    def _rank_key(item: tuple[str, list[Path]]) -> tuple[int, int, str, int]:
        st, files = item
        try:
            mtime_ns = max(p.stat().st_mtime_ns for p in files)
        except OSError:
            mtime_ns = 0
        if st.isdigit():
            return (1, int(st), st, mtime_ns)
        return (0, 0, st, mtime_ns)

    ranked = sorted(grouped.items(), key=_rank_key, reverse=True)
    snapshots: list[dict[str, Any]] = []
    for st, files in ranked[:max(1, limit)]:
        try:
            mtime_s = max(p.stat().st_mtime for p in files)
        except OSError:
            mtime_s = 0.0
        fnames = sorted(p.name for p in files)
        has_l0 = any(n.startswith(("summary_shared.md.", "memory_summary.")) for n in fnames)
        has_l1 = any(n.startswith("memory.") and n.endswith(".bak.md") for n in fnames)
        snapshots.append({
            "stamp": st,
            "timestamp": _stamp_to_unix_sec(st, mtime_s),
            "files": fnames,
            "has_l0": has_l0,
            "has_l1": has_l1,
        })

    req_stamp = (stamp or "").strip() or None
    if req_stamp and req_stamp not in grouped:
        raise ValueError(f"backup stamp not found: {req_stamp}")

    engine_hist_fn = getattr(engine, "get_consolidation_history", None)
    if callable(engine_hist_fn):
        target_stamp = req_stamp or (snapshots[0]["stamp"] if snapshots else None)
        raw_hist = engine_hist_fn(limit=limit, stamp=target_stamp)
        if isinstance(raw_hist, dict):
            l0_diff = str(raw_hist.get("l0_diff") or "")
            l1_diff = str(raw_hist.get("l1_diff") or "")
            raw_snaps = raw_hist.get("snapshots") or raw_hist.get("backups") or snapshots
            norm_snaps: list[dict[str, Any]] = []
            for item in raw_snaps:
                if isinstance(item, dict) and item.get("stamp"):
                    st_val = str(item["stamp"])
                    norm_snaps.append({
                        **item,
                        "stamp": st_val,
                        "timestamp": int(
                            item.get("timestamp")
                            or item.get("mtime")
                            or item.get("updated_at")
                            or _stamp_to_unix_sec(st_val)
                        ),
                        "files": list(item.get("files") or []),
                        "has_l0": bool(item.get("has_l0", True)),
                        "has_l1": bool(item.get("has_l1", True)),
                    })
                elif isinstance(item, str):
                    norm_snaps.append({
                        "stamp": item,
                        "timestamp": _stamp_to_unix_sec(item),
                        "files": [],
                        "has_l0": True,
                        "has_l1": True,
                    })
            return {
                **raw_hist,
                "consolidation": raw_hist.get("consolidation") or cstate,
                "snapshots": norm_snaps if norm_snaps else snapshots,
                "selected_stamp": raw_hist.get("selected_stamp") or raw_hist.get("stamp") or target_stamp,
                "l0_diff": l0_diff,
                "l1_diff": l1_diff,
                "l0_stats": raw_hist.get("l0_stats") or _diff_stats(l0_diff),
                "l1_stats": raw_hist.get("l1_stats") or _diff_stats(l1_diff),
            }

    selected_stamp = req_stamp or (snapshots[0]["stamp"] if snapshots else None)
    l0_diff = ""
    l1_diff = ""
    if selected_stamp and selected_stamp in grouped:
        ranked_stamps = [st for st, _ in ranked]
        idx = ranked_stamps.index(selected_stamp)
        before_l0, before_l1 = _read_backup_set_texts(grouped[selected_stamp])
        after_l0: str | None = None
        after_l1: str | None = None
        if idx > 0:
            after_l0, after_l1 = _read_backup_set_texts(grouped[ranked_stamps[idx - 1]])
        if after_l0 is None:
            after_l0 = engine.read_l0_summary("shared")
        if after_l1 is None:
            after_l1 = engine.read_l1_handbook()
        after_label = f"snapshot:{ranked_stamps[idx - 1]}" if idx > 0 else "current"
        if before_l0 is not None:
            l0_diff = "\n".join(
                difflib.unified_diff(
                    before_l0.splitlines(),
                    (after_l0 or "").splitlines(),
                    fromfile=f"index/summary_shared.md@{selected_stamp}",
                    tofile=f"index/summary_shared.md@{after_label}",
                    lineterm="",
                )
            )
        if before_l1 is not None:
            l1_diff = "\n".join(
                difflib.unified_diff(
                    before_l1.splitlines(),
                    (after_l1 or "").splitlines(),
                    fromfile=f"MEMORY.md@{selected_stamp}",
                    tofile=f"MEMORY.md@{after_label}",
                    lineterm="",
                )
            )

    return {
        "consolidation": cstate,
        "snapshots": snapshots,
        "selected_stamp": selected_stamp,
        "l0_diff": l0_diff,
        "l1_diff": l1_diff,
        "l0_stats": _diff_stats(l0_diff),
        "l1_stats": _diff_stats(l1_diff),
    }


def _parse_l0_hierarchy(l0_text: str) -> list[dict[str, Any]]:
    sec_meta = {
        "User Profile": ("用户背景画像", "概述你的主要技术栈、常用语言与维护的核心工程目录，供 AI 建立基础上下文。"),
        "User preferences": ("个人沟通与协作偏好", "常驻生效的沟通与审批偏好子章节，可在「核心规则」页可视化编辑。"),
        "General Tips": ("通用工程准则", "跨项目长期生效的防坑红线子章节，可在「核心规则」页可视化编辑。"),
        "What's in Memory": ("项目记忆路由索引", "按项目分组列出底层 L1/L2 文档的相对路径指针，引导 AI 按需向下深读。"),
    }
    matches = list(re.finditer(r"(?m)^##[ \t]+([^\r\n]+)\r?$", l0_text))
    sections: list[dict[str, Any]] = []
    for idx, match in enumerate(matches):
        heading = match.group(1).strip()
        end = matches[idx + 1].start() if idx + 1 < len(matches) else len(l0_text)
        body = l0_text[match.end():end].strip()
        zh_label, explain = sec_meta.get(heading, ("摘要子章节", "从属于 index/memory_summary.md 的二级章节。"))

        projects: list[dict[str, Any]] = []
        sub_matches = list(re.finditer(r"(?m)^###[ \t]+([^\r\n]+)\r?$", body))
        for s_idx, sub in enumerate(sub_matches):
            p_name = sub.group(1).strip()
            name_match = re.match(r"^(.+?)\s*\([`'\"]?([^`'\")]+)[`'\"]?\)\s*$", p_name)
            display_name = name_match.group(1).strip() if name_match else p_name
            ws_hint = name_match.group(2).strip() if name_match else ""
            p_end = sub_matches[s_idx + 1].start() if s_idx + 1 < len(sub_matches) else len(body)
            p_body = body[sub.end():p_end].strip()
            pointers = re.findall(r"((?:MEMORY\.md|(?:rollouts|rollout_summaries|notes|runbooks|skills)/[^\s`)>\"']+\.md))", p_body)
            projects.append({
                "name": p_name,
                "display_name": display_name,
                "workspace_hint": ws_hint,
                "body": p_body,
                "pointers": list(dict.fromkeys(pointers)),
                "pointer_count": len(set(pointers)) or len(re.findall(r"(?m)^[-*+]\s+", p_body)),
            })

        bullet_count = len(re.findall(r"(?m)^[ \t]{0,3}[-*+][ \t]+", body))
        hint = f"包含 {len(projects)} 个三级项目索引子项" if projects else (f"包含 {bullet_count} 条规则条目" if bullet_count else "文本段落章节")
        sections.append({
            "heading": heading,
            "zh_label": zh_label,
            "explain": explain,
            "body": body,
            "summary_hint": hint,
            "bullet_count": bullet_count,
            "project_count": len(projects),
            "projects": projects,
        })
    return sections


def _build_tree_payload(engine: Any, home: Path, cfg: Any, *, view: str = "default") -> dict[str, Any]:
    if view not in ("default", "shared", "agy", "codex"):
        raise ValueError("invalid L0 view")
    target_views = getattr(cfg, "target_views", None) or {}
    target_details = [{"target": str(t), "view": infer_target_view(t, target_views)} for t in cfg.instruction_targets]
    has_agy_target = any(d["view"] == "agy" for d in target_details)
    default_l0_view = "agy" if (has_agy_target or (home / "index/summary_agy.md").is_file()) else "shared"
    selected_view = default_l0_view if view == "default" else view

    raw_views = engine.read_l0_views()
    l0_views: dict[str, dict[str, Any]] = {}
    for v_name in ("shared", "agy", "codex"):
        v_text = raw_views.get(v_name, "")
        v_rules = engine._rule_lists(v_text)
        if v_name == "shared":
            rel_path = "index/summary_shared.md" if (home / "index/summary_shared.md").is_file() else "index/memory_summary.md"
            full_path = home / rel_path
            for_agent = ""
        else:
            spec = home / "index" / f"summary_{v_name}.md"
            rel_path = f"index/summary_{v_name}.md" if spec.is_file() else "index/memory_summary.md"
            full_path = spec if spec.is_file() else (home / "index/memory_summary.md")
            for_agent = v_name
        l0_views[v_name] = {
            "view": v_name,
            "path": rel_path,
            "exists": (home / "index" / (f"summary_{v_name}.md" if v_name != "shared" else "summary_shared.md")).is_file(),
            "content": v_text,
            "sections": _parse_l0_hierarchy(v_text),
            "managed_block": build_managed_block(v_text, home, full_l0_path=full_path, for_agent=for_agent),
            "tips_count": len(v_rules.get("tips", [])),
            "preferences_count": len(v_rules.get("preferences", [])),
        }

    l1_text = engine.read_l1_handbook()
    all_records = engine.list_records(status="all", limit=10000)

    runbooks_root = (home / "runbooks").resolve()

    def runbook_dict(r: MemoryRecord) -> dict[str, Any]:
        item = _record_json(r, home)
        helpers: list[str] = []
        helper_details: list[dict[str, str]] = []
        if r.source_file:
            raw_rb_file = home / r.source_file
            raw_rb_dir = raw_rb_file.parent
            rb_dir_resolved: Path | None = None
            if not raw_rb_file.is_symlink() and not raw_rb_dir.is_symlink():
                try:
                    cand_dir = raw_rb_dir.resolve()
                    cand_dir.relative_to(runbooks_root)
                    if cand_dir != runbooks_root and cand_dir.is_dir():
                        rb_dir_resolved = cand_dir
                except (OSError, ValueError):
                    rb_dir_resolved = None
            if rb_dir_resolved is not None:
                for f in sorted(rb_dir_resolved.rglob("*")):
                    if f.is_symlink() or not f.is_file() or f.name == "SKILL.md":
                        continue
                    try:
                        f_resolved = f.resolve()
                        f_resolved.relative_to(rb_dir_resolved)
                        rel_home = str(f_resolved.relative_to(home.resolve()))
                        rel_pkg = str(f_resolved.relative_to(rb_dir_resolved))
                    except (OSError, ValueError):
                        continue
                    helpers.append(rel_home)
                    preview = ""
                    try:
                        if f_resolved.stat().st_size <= 64_000:
                            preview = f_resolved.read_text(encoding="utf-8", errors="replace")[:8000]
                    except OSError:
                        preview = ""
                    helper_details.append({"path": rel_home, "rel_to_pkg": rel_pkg, "preview": preview})
        item["helper_files"] = helpers
        item["helper_details"] = helper_details
        return item

    is_live = lambda r: bool(r.is_active and r.clean_status == "active")
    cstate_path = home / "index" / "consolidation_state.json"
    cstate = {}
    if cstate_path.is_file():
        try:
            cstate = json.loads(cstate_path.read_text(encoding="utf-8"))
        except Exception:
            cstate = {}

    return {
        "memory_home": str(home),
        "instruction_targets": list(cfg.instruction_targets),
        "instruction_target_details": target_details,
        "sync_budgets": _compute_sync_budgets(engine, home, cfg),
        "default_l0_view": default_l0_view,
        "selected_l0_view": selected_view,
        "l0": l0_views[selected_view],
        "l0_views": l0_views,
        "l1": {
            "path": "MEMORY.md -> knowledge_base/memory.md",
            "content": l1_text,
            "task_groups": [_record_json(r, home) for r in all_records if r.category == "task_group" and is_live(r)],
            "archived_groups": [_record_json(r, home) for r in all_records if r.category == "task_group" and not is_live(r)],
        },
        "l2": {
            "notes": [_record_json(r, home) for r in all_records if r.category in ("note", "preference", "tip", "troubleshooting") and is_live(r)],
            "rollouts": [_record_json(r, home) for r in all_records if r.category == "rollout" and is_live(r)],
            "runbooks": [runbook_dict(r) for r in all_records if r.category == "runbook" and is_live(r)],
            "archived": [_record_json(r, home) for r in all_records if r.category != "task_group" and not is_live(r)],
        },
        "consolidation": cstate,
    }
