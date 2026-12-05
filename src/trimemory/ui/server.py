from __future__ import annotations

from dataclasses import replace
import difflib
import hashlib
import inspect
import json
from pathlib import Path
import re
import socketserver
import threading
import time
from typing import Any
from urllib.parse import parse_qs, unquote, urlsplit
from uuid import uuid4
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from ..config import ScheduleConfig, load_config, normalize_language, resolve_memory_home, save_config
from ..launchd_ctl import apply_launchd_schedule, inspect_launchd_schedule
from ..models import MemoryRecord, VALID_APPLICABILITIES, VALID_CATEGORIES
from ..pipelines.async_pipeline import sync_current_instructions
from ..sync_targets import (
    DEFAULT_MAX_TARGET_FILE_BYTES,
    build_managed_block,
    infer_target_view,
    sync_instruction_targets,
)


STATIC_DIR = Path(__file__).resolve().parent / "static"
STATIC_ROUTES: dict[str, tuple[str, str]] = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/static/styles.css": ("styles.css", "text/css; charset=utf-8"),
    "/static/i18n.js": ("i18n.js", "application/javascript; charset=utf-8"),
    "/static/app.js": ("app.js", "application/javascript; charset=utf-8"),
}


def _read_static_text(filename: str) -> str:
    return (STATIC_DIR / filename).read_text(encoding="utf-8")


HTML = _read_static_text("index.html")


def _accepts_kwarg(fn: Any, name: str) -> bool:
    try:
        params = inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return False
    return name in params or any(
        p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
    )


def _content_version(data: Any) -> str:
    return hashlib.sha256(json.dumps(data, ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()


def _rules_json(rules: dict[str, Any]) -> dict[str, Any]:
    return {**rules, "version": _content_version({key: rules[key] for key in ("tips", "preferences")})}


def _parse_disk_markdown(text: str) -> tuple[dict[str, Any], str]:
    try:
        from ..storage.engine import _parse_markdown
        return _parse_markdown(text)
    except ImportError:
        meta: dict[str, Any] = {}
        body = text
        if text.startswith("---\n") and "\n---\n" in text[4:]:
            head, body = text[4:].split("\n---\n", 1)
            for line in head.splitlines():
                key, sep, value = line.partition(":")
                if sep:
                    key, value = key.strip(), value.strip()
                    try:
                        meta[key] = json.loads(value)
                    except (ValueError, TypeError):
                        meta[key] = value
            body = body.lstrip("\n")
        return meta, body


def _record_disk_path(record: Any, home: Path | None) -> Path | None:
    if home is None or not getattr(record, "source_file", None) or getattr(record, "category", "") == "task_group":
        return None
    base = home.resolve()
    raw_path = Path(str(record.source_file))
    candidate = raw_path if raw_path.is_absolute() else (base / raw_path)
    try:
        if candidate.is_symlink():
            return None
        resolved = candidate.resolve()
        resolved.relative_to(base)
    except (OSError, ValueError):
        return None
    return resolved


def _disk_source_sha256(record: Any, home: Path | None) -> str | None:
    path = _record_disk_path(record, home)
    if path is None or not path.is_file() or path.is_symlink():
        return None
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _overlay_live_disk(data: dict[str, Any], record: Any, home: Path | None) -> dict[str, Any]:
    path = _record_disk_path(record, home)
    if path is None or not path.is_file() or path.is_symlink():
        return data
    raw_bytes = path.read_bytes()
    disk_sha = hashlib.sha256(raw_bytes).hexdigest()
    if disk_sha == data.get("source_sha256"):
        return data
    text = raw_bytes.decode("utf-8", errors="replace")
    meta, body = _parse_disk_markdown(text)
    if (
        not data.get("source_sha256")
        and not meta
        and not re.search(r"(?m)^#\s+", body)
        and body.strip() == str(data.get("summary") or "").strip()
    ):
        out = dict(data)
        out["source_sha256"] = disk_sha
        return out
    out = dict(data)
    title_match = re.search(r"(?m)^#\s+(.+)$", body)
    title = title_match.group(1).strip() if title_match else str(meta.get("title") or out.get("title") or "")
    summary = re.sub(r"^#\s+[^\n]+\n+", "", body, count=1).strip() if title_match else body.strip()
    raw_mem = meta["raw_memory"] if isinstance(meta.get("raw_memory"), str) else str(out.get("raw_memory") or "")
    try:
        extraction = json.loads(raw_mem)
    except (TypeError, ValueError):
        extraction = None
    if isinstance(extraction, dict) and "rollout_summary" in extraction:
        if str(extraction.get("rollout_summary") or "").strip() != summary:
            extraction["rollout_summary"] = summary
            for field in ("extracted_preferences", "extracted_tips"):
                explicit = meta.get(field)
                extraction[field] = explicit if isinstance(explicit, list) and all(isinstance(v, str) for v in explicit) else []
            raw_mem = json.dumps(extraction, ensure_ascii=False)
    elif isinstance(extraction, dict) and "promoted_from" in extraction:
        pass
    elif str(out.get("summary") or "").strip() != summary or not raw_mem:
        raw_mem = summary
    out["title"] = title
    out["summary"] = summary
    out["raw_memory"] = raw_mem
    if "workspace" in meta:
        out["workspace"] = str(meta["workspace"] or "")
    elif "cwd" in meta:
        out["workspace"] = str(meta["cwd"] or "")
    if isinstance(meta.get("tags"), list) and all(isinstance(t, str) for t in meta["tags"]):
        out["tags"] = list(meta["tags"])
    if isinstance(meta.get("applicability"), str) and meta["applicability"] in VALID_APPLICABILITIES:
        out["applicability"] = meta["applicability"]
    if isinstance(meta.get("category"), str) and meta["category"] in VALID_CATEGORIES:
        out["category"] = meta["category"]
    if "is_active" in meta and isinstance(meta["is_active"], (int, bool)):
        out["is_active"] = int(meta["is_active"])
    if isinstance(meta.get("clean_status"), str) and meta["clean_status"]:
        out["clean_status"] = meta["clean_status"]
    out["source_sha256"] = disk_sha
    return out


def _record_json(record: Any, home: Path | None = None) -> dict[str, Any]:
    data = _overlay_live_disk(record.to_dict(), record, home)
    content = {key: data[key] for key in ("id", "title", "summary", "raw_memory", "workspace", "tags", "category",
                                        "applicability", "is_active", "clean_status", "source_file", "source_sha256")}
    return {**data, "version": _content_version(content)}


def _require_managed_record(category: str) -> None:
    if category == "task_group":
        raise ValueError("task_group content is maintained by Stage-2 and is read-only")


def _edit_record(data: dict[str, Any], record: MemoryRecord | None = None) -> MemoryRecord:
    title = str(data.get("title", record.title if record else "")).strip()
    if not title:
        raise ValueError("title is required")
    category = str(data.get("category", record.category if record else "note"))
    if category not in VALID_CATEGORIES:
        raise ValueError("invalid category")
    _require_managed_record(category)
    if record:
        _require_managed_record(record.category)
    default_app = (record.applicability or "unknown") if record else "universal"
    applicability = str(data.get("applicability", default_app)).strip() or default_app
    if applicability not in VALID_APPLICABILITIES:
        raise ValueError("invalid applicability")
    has_body = "raw_memory" in data or "body" in data
    body = str(data.get("raw_memory", data.get("body", ""))) if has_body else (record.summary if record else "")
    workspace = str(data.get("workspace", record.workspace if record else ""))
    tags = data.get("tags", record.tags if record else [])
    if not isinstance(tags, list) or not all(isinstance(tag, str) for tag in tags):
        raise ValueError("tags must be a list of strings")
    raw_memory = record.raw_memory if record and not has_body else body
    if record:
        try:
            extraction = json.loads(record.raw_memory)
        except (TypeError, ValueError):
            extraction = None
        if isinstance(extraction, dict) and "rollout_summary" in extraction:
            extraction["applicability"] = applicability
            extraction["workspace"] = workspace
            if "workspace" in data:
                extraction["scope"] = "project" if workspace.strip() else "global"
            if has_body:
                extraction["rollout_summary"] = body
                if extraction.get("scope", "global") == "project":
                    extraction["extracted_tips"] = []
                    extraction["extracted_preferences"] = []
                elif category in ("preference", "tip"):
                    target_field = "extracted_preferences" if category == "preference" else "extracted_tips"
                    other_field = "extracted_tips" if category == "preference" else "extracted_preferences"
                    extraction[target_field] = [body.strip()] if body.strip() else []
                    extraction[other_field] = []
            raw_memory = json.dumps(extraction, ensure_ascii=False)
        elif isinstance(extraction, dict) and "promoted_from" in extraction:
            # Preserve promoted runbook provenance metadata while storing edited Markdown in `summary`.
            raw_memory = record.raw_memory
    values = dict(title=title, category=category, applicability=applicability,
                  raw_memory=raw_memory, summary=body,
                  workspace=workspace, tags=tags)
    if record:
        values["updated_at"] = int(time.time())
        values["consolidated_at"] = None
        return replace(record, **values)
    key = "note-" + uuid4().hex[:12]
    return MemoryRecord(id=key, slug=key, source_agent="manual", **values)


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


def _attach_record_bridge(
    engine: Any,
    home: Path,
    record: MemoryRecord,
    group_title: str,
) -> dict[str, Any]:
    clean_group = group_title.strip()
    if not clean_group:
        raise ValueError("group_title is required")
    _require_managed_record(record.category)
    if not (record.is_active == 1 and record.clean_status == "active"):
        raise ValueError("only active L2 records can be attached to a Task Group")

    attach_fn = getattr(engine, "attach_record_to_group", None)
    if callable(attach_fn):
        res = attach_fn(record.id, clean_group)
        if isinstance(res, dict):
            changed_flag = bool(res.get("attached", res.get("changed", False)))
            already_flag = bool(res.get("already_linked", res.get("already_attached", False)))
            return {
                "status": "ok",
                **res,
                "attached": changed_flag,
                "changed": changed_flag,
                "already_linked": already_flag,
                "audit": res.get("audit") or engine.audit_hierarchy(),
            }

    from ..hierarchy import append_items_to_group_refs, parse_l1_groups, render_record_ref_item
    from ..storage.engine import _atomic_text, _parse_markdown, _prune_index_backups

    with engine._state.lock("storage", timeout=30), engine._state.lock("consolidation", timeout=30):
        old_l1 = engine.read_l1_handbook()
        if not old_l1.strip():
            raise ValueError("MEMORY.md is empty; cannot attach record")
        l1_meta, _ = _parse_markdown(old_l1)
        statuses = l1_meta.get("trimemory_task_groups") or l1_meta.get("agent_memory_task_groups", {})
        if not isinstance(statuses, dict):
            statuses = {}
        active_groups = [g for g in parse_l1_groups(old_l1, statuses) if g.is_active]
        target_grp = next((g for g in active_groups if g.title == clean_group), None)
        if target_grp is None:
            target_grp = next((g for g in active_groups if g.title.casefold() == clean_group.casefold()), None)
        if target_grp is None:
            raise ValueError(f"active task group not found: {clean_group}")

        ref_item = render_record_ref_item(record)
        existing_tokens = {
            tok
            for item in target_grp.ref_items
            for tok in (item.authoritative_token, engine._canon_rel_file(item.authoritative_token))
            if tok
        }
        rec_tokens = {
            tok
            for tok in (
                record.id,
                record.source_file or "",
                engine._canon_rel_file(record.source_file or ""),
                ref_item.authoritative_token,
            )
            if tok
        }
        if rec_tokens & existing_tokens:
            return {
                "status": "ok",
                "attached": False,
                "already_linked": True,
                "record_id": record.id,
                "group": target_grp.title,
                "ref": ref_item.render(),
                "audit": engine.audit_hierarchy(_consolidation_locked=True),
            }

        updated_l1 = append_items_to_group_refs(old_l1, {target_grp.title: [ref_item]})
        changed = updated_l1 != old_l1
        backup_path_str = ""
        if changed:
            backup_dir = home / "index" / ".backups"
            backup_dir.mkdir(parents=True, exist_ok=True)
            backup_path = backup_dir / f"memory.{time.time_ns()}.bak.md"
            _atomic_text(backup_path, old_l1)
            _prune_index_backups(backup_dir, keep=20)
            _atomic_text(home / "knowledge_base" / "memory.md", updated_l1)
            now = int(time.time())
            with engine._connect() as conn:
                engine._sync_task_groups(conn, updated_l1, now)
                conn.commit()
            backup_path_str = str(backup_path)
        return {
            "status": "ok",
            "attached": changed,
            "record_id": record.id,
            "group": target_grp.title,
            "ref": ref_item.render(),
            **({"backup": backup_path_str} if backup_path_str else {}),
            "audit": engine.audit_hierarchy(_consolidation_locked=True),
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


class _LocalThreadingHTTPServer(ThreadingHTTPServer):
    """Avoid blocking reverse DNS (socket.getfqdn) on loopback binds."""

    def server_bind(self) -> None:
        socketserver.TCPServer.server_bind(self)
        host, port = self.server_address[:2]
        self.server_name = str(host)
        self.server_port = int(port)


def create_ui_server(*, memory_home: str | Path | None = None, port: int = 0,
                     config: Any = None) -> ThreadingHTTPServer:
    from ..storage import StateManager, StorageEngine

    home = resolve_memory_home(memory_home)
    cfg = config or load_config(home)
    engine = StorageEngine(memory_home=home)
    state = StateManager(memory_home=home)

    def _active_cfg() -> Any:
        return load_config(home) if (config is None and (home / "config.json").is_file()) else cfg

    action_names = (
        "scan",
        "consolidate",
        "consolidate-preview",
        "compact-group",
        "sync-instructions",
        "reindex",
        "audit-fix",
        "audit-purge",
        "promote-runbook",
        "eval-search",
    )
    parameterized_actions = frozenset({"compact-group", "audit-fix", "audit-purge", "promote-runbook", "eval-search"})
    actions_lock = threading.Lock()
    action_states: dict[str, dict[str, Any]] = {
        name: {
            "action": name,
            "running": False,
            "run_id": 0,
            "started_at": None,
            "finished_at": None,
            "status": "idle",
            "result": None,
            "error": None,
        }
        for name in action_names
    }
    action_events: dict[str, threading.Event] = {}
    action_seq = 0

    def _snapshot_actions() -> dict[str, dict[str, Any]]:
        with actions_lock:
            return {name: dict(info) for name, info in action_states.items()}

    def _execute_action(action: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        cur_cfg = _active_cfg()
        opts = payload or {}
        if action == "scan":
            from ..pipelines import run_scan
            return run_scan(memory_home=home, config=cur_cfg)
        if action == "consolidate":
            from ..pipelines import run_consolidate
            return run_consolidate(memory_home=home, config=cur_cfg)
        if action == "consolidate-preview":
            from ..pipelines import run_consolidate
            return run_consolidate(memory_home=home, config=cur_cfg, dry_run=True)
        if action == "compact-group":
            from ..pipelines import run_consolidate
            group_title = str(opts.get("group_title") or "").strip()
            if not group_title:
                raise ValueError("group_title is required")
            dry = bool(opts.get("dry_run", True))
            return run_consolidate(
                memory_home=home,
                config=cur_cfg,
                compact_group=group_title,
                dry_run=dry,
            )
        if action == "sync-instructions":
            with state.lock("consolidate", timeout=10.0):
                return {
                    "status": "ok",
                    "synced_targets": sync_current_instructions(engine, state, cur_cfg),
                }
        if action == "reindex":
            with state.lock("consolidate", timeout=10.0):
                return engine.reindex_from_markdown()
        if action == "audit-fix":
            include_unscoped = bool(opts.get("include_unscoped", False))
            with state.lock("consolidate", timeout=15.0):
                if _accepts_kwarg(engine.repair_hierarchy_links, "include_unscoped"):
                    repair = engine.repair_hierarchy_links(include_unscoped=include_unscoped)
                else:
                    repair = engine.repair_hierarchy_links()
            return {"status": "ok", "repair": repair, "audit": engine.audit_hierarchy()}
        if action == "audit-purge":
            dry = bool(opts.get("dry_run", True))
            do_noise = bool(opts.get("purge_noise", True))
            do_mat = bool(opts.get("materialize_linked", False))
            do_prune = bool(opts.get("prune_state", True))
            do_cold = bool(opts.get("archive_cold", False))
            cold_days = max(1, int(opts.get("cold_days", 90)))
            only_unlinked = bool(opts.get("only_unlinked", True))
            missing_days = max(1, int(opts.get("missing_max_age_days", 30)))
            out: dict[str, Any] = {"status": "ok", "dry_run": dry}
            with state.lock("consolidate", timeout=15.0):
                if do_noise:
                    out["purge_noise"] = engine.purge_legacy_noise_and_calibrate(
                        dry_run=dry,
                        materialize_linked_sqlite=do_mat,
                    )
                if do_prune:
                    out["prune_state"] = state.prune_stale_sessions(
                        missing_max_age_days=missing_days,
                        dry_run=dry,
                    )
                if do_cold:
                    out["archive_cold"] = engine.archive_cold_records(
                        min_age_days=cold_days,
                        only_unlinked=only_unlinked,
                        dry_run=dry,
                    )
            out["audit"] = engine.audit_hierarchy()
            return out
        if action == "promote-runbook":
            from ..pipelines import run_promote_to_runbook
            raw_ids = opts.get("record_ids")
            if isinstance(raw_ids, str):
                rec_ids = [raw_ids]
            elif isinstance(raw_ids, list):
                rec_ids = [str(x) for x in raw_ids if str(x).strip()]
            else:
                rec_ids = []
            if not rec_ids:
                raise ValueError("record_ids must be a non-empty list")
            return run_promote_to_runbook(
                rec_ids,
                slug=str(opts.get("slug") or ""),
                title=str(opts.get("title") or ""),
                supersede_sources=bool(opts.get("supersede_sources", False)),
                dry_run=bool(opts.get("dry_run", True)),
                memory_home=home,
                config=cur_cfg,
            )
        if action == "eval-search":
            from ..eval_harness import run_search_eval
            top_k = max(1, min(20, int(opts.get("top_k", 5))))
            sample_limit = max(1, min(100, int(opts.get("sample_limit", 30))))
            return run_search_eval(memory_home=home, top_k=top_k, sample_limit=sample_limit)
        raise KeyError(action)

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def _reply(self, code: int, data: Any, html: bool = False, content_type: str | None = None) -> None:
            if content_type is None:
                content_type = "text/html; charset=utf-8" if html else "application/json; charset=utf-8"
            is_text_payload = html or content_type != "application/json; charset=utf-8"
            body = data.encode("utf-8") if is_text_payload else json.dumps(data, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Security-Policy", "default-src 'self'; img-src 'self' data:; script-src 'self'; style-src 'self' 'unsafe-inline'; frame-ancestors 'none'")
            self.end_headers()
            self.wfile.write(body)

        def _allowed(self) -> bool:
            port = self.server.server_address[1]
            hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}
            host = self.headers.get("Host", "")
            origin = self.headers.get("Origin")
            return host in hosts and (not origin or origin in {f"http://{host}"})

        def _body(self, max_bytes: int = 1_000_000) -> dict[str, Any]:
            size = int(self.headers.get("Content-Length", "0"))
            if size < 0 or size > max_bytes:
                raise ValueError("request body too large")
            if not size:
                return {}
            if self.headers.get_content_type() != "application/json":
                raise ValueError("expected application/json")
            data = json.loads(self.rfile.read(size).decode("utf-8"))
            if not isinstance(data, dict):
                raise ValueError("expected a JSON object")
            return data

        def _route(self) -> None:
            if not self._allowed():
                self._reply(403, {"error": "invalid host or origin"})
                return
            url = urlsplit(self.path)
            path = url.path
            method = self.command
            if path == "/favicon.ico" and method == "GET":
                self._reply(204, "", html=True)
                return
            if method == "GET" and path in STATIC_ROUTES:
                filename, mime_type = STATIC_ROUTES[path]
                self._reply(200, _read_static_text(filename), content_type=mime_type)
                return
            parts = [unquote(part) for part in path.strip("/").split("/")]
            if not parts or parts[0] != "api":
                self._reply(404, {"error": "not found"})
                return
            if method == "GET" and parts == ["api", "tree"]:
                q = parse_qs(url.query, keep_blank_values=True)
                req_view = q.get("view", ["default"])[0] or "default"
                self._reply(200, _build_tree_payload(engine, home, _active_cfg(), view=req_view))
                return
            if method == "GET" and parts == ["api", "stats"]:
                from ..providers import summarize_provider_telemetry

                cur_cfg = _active_cfg()
                tv = getattr(cur_cfg, "target_views", None) or {}
                state_data = state.load()
                self._reply(200, {
                    "stats": engine.stats(),
                    "memory_home": str(home),
                    "instruction_targets": list(cur_cfg.instruction_targets),
                    "instruction_target_details": [
                        {"target": str(t), "view": infer_target_view(t, tv)} for t in cur_cfg.instruction_targets
                    ],
                    "sync_budgets": _compute_sync_budgets(engine, home, cur_cfg),
                    "instruction_sync_pending": bool(state_data.get("instruction_sync_pending")),
                    "instruction_sync_failures": list(state_data.get("instruction_sync_failures") or []),
                    "last_runs": _read_last_runs(state, home),
                    "telemetry": summarize_provider_telemetry(home),
                    "actions": _snapshot_actions(),
                })
                return
            if method == "GET" and parts == ["api", "history"]:
                q = parse_qs(url.query, keep_blank_values=True)
                req_stamp = (q.get("stamp", [""])[0] or "").strip() or None
                raw_limit = q.get("limit", ["20"])[0] or "20"
                limit_val = max(1, min(50, int(raw_limit)))
                self._reply(200, _build_history_payload(engine, home, limit=limit_val, stamp=req_stamp))
                return
            if method == "GET" and parts == ["api", "actions"]:
                self._reply(200, {"actions": _snapshot_actions()})
                return
            if method == "GET" and parts == ["api", "audit"]:
                self._reply(200, engine.audit_hierarchy())
                return
            if method == "GET" and parts == ["api", "memories"]:
                q = parse_qs(url.query, keep_blank_values=True)
                value = lambda name, default="": q.get(name, [default])[0]
                status = value("status", "active")
                if status not in ("active", "archived", "all"):
                    raise ValueError("invalid status")
                applicability = value("applicability")
                if applicability and applicability not in VALID_APPLICABILITIES:
                    raise ValueError("invalid applicability")
                cold_only = value("cold_only") in ("1", "true")
                filters = dict(
                    source_agent=value("source_agent"),
                    category=value("category"),
                    workspace=value("workspace"),
                    for_agent=value("for_agent"),
                    applicability=applicability,
                )
                if value("q"):
                    limit = 100
                    if status == "archived" or filters["workspace"] or cold_only:
                        stats = engine.stats()
                        limit = max(limit, stats.get("active_count", 0) + stats.get("archived_count", 0))
                    records = engine.search(value("q"), include_inactive=status != "active", limit=limit, **filters)
                    if filters["workspace"]:
                        records = [r for r in records if r.workspace == filters["workspace"]]
                    if status == "archived":
                        records = [r for r in records if not r.is_active or r.clean_status != "active"]
                else:
                    fetch_limit = 10000 if cold_only else 100
                    records = engine.list_records(status=status, limit=fetch_limit, **filters)
                if cold_only:
                    cold_cutoff = int(time.time()) - 30 * 86400
                    records = [
                        r for r in records
                        if r.is_active == 1
                        and r.clean_status == "active"
                        and r.category in ("rollout", "troubleshooting", "note", "runbook")
                        and r.recall_count == 0
                        and 0 < r.created_at < cold_cutoff
                    ]
                records = records[:200 if cold_only else 100]
                self._reply(200, {"memories": [_record_json(r, home) for r in records]})
                return
            if method == "GET" and len(parts) == 3 and parts[:2] == ["api", "memories"]:
                record = engine.get_record(parts[2])
                self._reply(200, {"record": _record_json(record, home)}) if record else self._reply(404, {"error": "not found"})
                return
            if method == "GET" and parts == ["api", "rules"]:
                q = parse_qs(url.query, keep_blank_values=True)
                req_view = q.get("view", ["default"])[0] or "default"
                rules_payload = _rules_json(engine.get_rules(req_view))
                shared_tips = rules_payload.get("shared_tips", rules_payload.get("tips", []) if req_view in ("default", "shared") else [])
                shared_prefs = rules_payload.get("shared_preferences", rules_payload.get("preferences", []) if req_view in ("default", "shared") else [])
                self._reply(200, {
                    **rules_payload,
                    "view": "shared" if req_view == "default" else req_view,
                    "shared_tips": shared_tips,
                    "shared_preferences": shared_prefs,
                })
                return
            if method == "GET" and parts == ["api", "sessions"]:
                self._reply(200, {"sessions": state.list_sessions()})
                return
            if method == "GET" and parts == ["api", "import", "sources"]:
                from ..importers import detect_sources

                q = parse_qs(url.query, keep_blank_values=True)
                proj_path = (q.get("project_path", [""])[0] or "").strip() or None
                self._reply(200, detect_sources(memory_home=home, project_path=proj_path))
                return
            if method == "GET" and parts == ["api", "schedule"]:
                live_cfg = load_config(home) if (home / "config.json").is_file() else cfg
                ld = inspect_launchd_schedule(home)
                self._reply(200, {
                    "schedule": {
                        "scan_interval_minutes": int(live_cfg.schedule.scan_interval_minutes),
                        "idle_minutes": max(1, int(round(live_cfg.ingest.idle_seconds / 60))),
                        "max_scan_per_run": int(live_cfg.ingest.max_scan_per_run),
                        "consolidate_hour": int(live_cfg.schedule.consolidate_hour),
                        "consolidate_minute": int(live_cfg.schedule.consolidate_minute),
                        "enabled_adapters": list(live_cfg.ingest.enabled_adapters),
                        "language": normalize_language(getattr(live_cfg, "language", "auto")),
                    },
                    "launchd": ld,
                })
                return
            body_limit = 5_000_000 if (len(parts) >= 2 and parts[:2] == ["api", "import"]) else 1_000_000
            data = self._body(max_bytes=body_limit) if method in ("POST", "PUT", "DELETE") else {}
            if method == "POST" and parts == ["api", "import", "preview"]:
                from ..importers import preview_import

                raw_tags = data.get("extra_tags") or []
                if isinstance(raw_tags, str):
                    raw_tags = [x.strip() for x in raw_tags.split(",") if x.strip()]
                elif not isinstance(raw_tags, list):
                    raise ValueError("extra_tags must be a list or comma-separated string")
                res = preview_import(
                    source=str(data.get("source") or "auto"),
                    path=str(data.get("path") or "").strip() or None,
                    text=str(data.get("text") or ""),
                    files=data.get("files") if isinstance(data.get("files"), list) else None,
                    split_mode=str(data.get("split_mode") or "auto"),
                    default_category=str(data.get("default_category") or ""),
                    default_workspace=str(data.get("default_workspace") or ""),
                    default_applicability=str(data.get("default_applicability") or "universal"),
                    extra_tags=[str(x) for x in raw_tags],
                    memory_home=home,
                )
                self._reply(200, res)
                return
            if method == "POST" and parts == ["api", "import", "execute"]:
                from ..importers import execute_import

                items = data.get("items")
                if not isinstance(items, list):
                    raise ValueError("items must be a list")
                res = execute_import(
                    items,
                    memory_home=home,
                    create_backup=bool(data.get("create_backup", True)),
                    force_unchanged=bool(data.get("force_unchanged", False)),
                    run_consolidate=bool(data.get("run_consolidate", False)),
                    config=_active_cfg(),
                )
                self._reply(200, res)
                return
            if method == "PUT" and parts == ["api", "schedule"]:
                def _req_int(key: str, lo: int, hi: int, label: str) -> int:
                    raw_val = data.get(key)
                    if isinstance(raw_val, bool) or not isinstance(raw_val, (int, float)):
                        raise ValueError(f"{label} must be an integer between {lo} and {hi}")
                    ival = int(raw_val)
                    if raw_val != ival or ival < lo or ival > hi:
                        raise ValueError(f"{label} is out of range ({lo}..{hi})")
                    return ival

                scan_min = _req_int("scan_interval_minutes", 5, 1440, "scan_interval_minutes")
                idle_min = _req_int("idle_minutes", 5, 1440, "idle_minutes")
                cons_hour = _req_int("consolidate_hour", 0, 23, "consolidate_hour")
                cons_min = _req_int("consolidate_minute", 0, 59, "consolidate_minute")
                req_lang = data.get("language")
                if req_lang is not None and str(req_lang).strip().lower() not in ("auto", "en", "zh", "en-us", "zh-cn"):
                    raise ValueError("language must be one of: auto, en, zh")

                with state.lock("consolidate", timeout=10.0):
                    base_cfg = load_config(home) if (home / "config.json").is_file() else cfg
                    base_cfg.schedule = ScheduleConfig(
                        scan_interval_minutes=scan_min,
                        consolidate_hour=cons_hour,
                        consolidate_minute=cons_min,
                    )
                    base_cfg.ingest.idle_seconds = idle_min * 60
                    if req_lang is not None:
                        base_cfg.language = normalize_language(req_lang)
                    save_config(base_cfg, home)
                    cfg.schedule = base_cfg.schedule
                    cfg.ingest.idle_seconds = base_cfg.ingest.idle_seconds
                    cfg.language = base_cfg.language
                    ld_result = apply_launchd_schedule(home, base_cfg.schedule)
                self._reply(200, {
                    "schedule": {
                        "scan_interval_minutes": scan_min,
                        "idle_minutes": idle_min,
                        "max_scan_per_run": int(base_cfg.ingest.max_scan_per_run),
                        "consolidate_hour": cons_hour,
                        "consolidate_minute": cons_min,
                        "enabled_adapters": list(base_cfg.ingest.enabled_adapters),
                        "language": base_cfg.language,
                    },
                    "launchd": ld_result,
                })
                return
            if method == "POST" and parts == ["api", "memories"]:
                with state.lock("consolidate", timeout=10.0):
                    saved = engine.upsert_record(_edit_record(data), mark_consolidated=False)
                self._reply(201, {"record": _record_json(saved, home)})
                return
            if len(parts) == 3 and parts[:2] == ["api", "memories"] and method in ("PUT", "DELETE"):
                with state.lock("consolidate", timeout=10.0):
                    record = engine.get_record(parts[2])
                    if not record:
                        self._reply(404, {"error": "not found"})
                        return
                    _require_managed_record(record.category)
                    if method == "PUT":
                        if record.source_file and record.source_sha256 and record.category != "task_group":
                            disk_sha = _disk_source_sha256(record, home)
                            if disk_sha != record.source_sha256:
                                self._reply(409, {"error": "磁盘文件已被外部修改或删除，请先执行「重建搜索索引」或刷新后再保存。"})
                                return
                        if "expected_version" in data and data["expected_version"] != _record_json(record, home)["version"]:
                            self._reply(409, {"error": "文档已被其他操作更新，请刷新后再保存。"})
                            return
                        saved = engine.upsert_record(_edit_record(data, record), mark_consolidated=False)
                        result = {"record": _record_json(saved, home)}
                    else:
                        result = {"deleted": engine.delete_record(parts[2])}
                self._reply(200, result)
                return
            if method == "POST" and len(parts) == 4 and parts[:2] == ["api", "memories"] and parts[3] == "archive":
                if not isinstance(data.get("active"), bool):
                    raise ValueError("active must be a boolean")
                with state.lock("consolidate", timeout=10.0):
                    record = engine.archive_record(parts[2], active=data["active"])
                self._reply(200, {"record": _record_json(record, home)}) if record else self._reply(404, {"error": "not found"})
                return
            if method == "POST" and len(parts) == 4 and parts[:2] == ["api", "memories"] and parts[3] == "attach":
                group_title = str(data.get("group_title") or "").strip()
                if not group_title:
                    raise ValueError("group_title is required")
                with state.lock("consolidate", timeout=15.0):
                    record = engine.get_record(parts[2])
                    if not record:
                        self._reply(404, {"error": "not found"})
                        return
                    attach_res = _attach_record_bridge(engine, home, record, group_title)
                self._reply(200, attach_res)
                return
            if method == "PUT" and parts == ["api", "rules"]:
                tips, prefs = data.get("tips"), data.get("preferences")
                req_view = str(data.get("view", "default") or "default")
                if not all(isinstance(x, list) and all(isinstance(y, str) for y in x) for x in (tips, prefs)):
                    raise ValueError("tips and preferences must be lists of strings")
                cur_cfg = _active_cfg()
                with state.lock("consolidate", timeout=10.0):
                    if "expected_version" in data and data["expected_version"] != _rules_json(engine.get_rules(req_view))["version"]:
                        self._reply(409, {"error": "规则已被其他操作更新，请刷新后再保存。"})
                        return
                    result = engine.save_rules(tips=tips, preferences=prefs, view=req_view)
                    synced = sync_current_instructions(engine, state, cur_cfg) if data.get("sync", True) else []
                self._reply(200, {"rules": _rules_json(result), "view": "shared" if req_view == "default" else req_view, "synced_targets": synced})
                return
            if method == "POST" and parts == ["api", "rules", "dedupe"]:
                from ..rules import bullet_key, rule_overlap_ratio

                section = str(data.get("section") or "").strip()
                remove_rule = str(data.get("remove_rule") or "").strip()
                keep_rule = str(data.get("keep_rule") or "").strip()
                req_view = str(data.get("view") or "shared").strip()
                if section not in ("tips", "preferences"):
                    raise ValueError("section must be 'tips' or 'preferences'")
                if not remove_rule or not keep_rule:
                    raise ValueError("remove_rule and keep_rule are required")
                if bullet_key(remove_rule) == bullet_key(keep_rule):
                    raise ValueError("remove_rule and keep_rule must differ")
                if rule_overlap_ratio(remove_rule, keep_rule) < 0.65:
                    raise ValueError("rules are not near-duplicates (overlap < 0.65)")

                cur_cfg = _active_cfg()
                rem_key = bullet_key(remove_rule)
                keep_key = bullet_key(keep_rule)
                valid_dedupe_views = {
                    "shared": ["shared"],
                    "agy_only": ["agy_only"],
                    "codex_only": ["codex_only"],
                    "mixed_agy": ["agy_only", "shared"],
                    "mixed_codex": ["codex_only", "shared"],
                    "agy": ["agy_only", "shared"],
                    "codex": ["codex_only", "shared"],
                }
                if req_view not in valid_dedupe_views:
                    raise ValueError("invalid dedupe view: " + req_view)
                candidate_views = valid_dedupe_views[req_view]
                removed_from: str | None = None
                promoted_to_shared = False
                with state.lock("consolidate", timeout=10.0):
                    keep_views: list[str] = []
                    keep_text_by_view: dict[str, str] = {}
                    for v_probe in ("shared", "agy_only", "codex_only"):
                        r_probe = engine.get_rules(v_probe)
                        for x in r_probe.get(section, []):
                            if bullet_key(x) == keep_key:
                                keep_views.append(v_probe)
                                keep_text_by_view[v_probe] = x
                                break
                    if not keep_views:
                        self._reply(409, {"error": "待保留的规则已不存在，请刷新后重试。"})
                        return
                    for v_name in candidate_views:
                        cur_rules = engine.get_rules(v_name)
                        sec_items = list(cur_rules.get(section, []))
                        filtered = [x for x in sec_items if bullet_key(x) != rem_key]
                        if len(filtered) < len(sec_items):
                            # If removing a shared rule in favor of a single-client rule, promote the kept rule
                            # into `shared` so the opposite client never silently loses coverage.
                            if v_name == "shared" and "shared" not in keep_views:
                                kept_source = keep_views[0]
                                kept_item = keep_text_by_view[kept_source]
                                filtered.append(kept_item)
                                promoted_to_shared = True
                            new_tips = filtered if section == "tips" else list(cur_rules.get("tips", []))
                            new_prefs = filtered if section == "preferences" else list(cur_rules.get("preferences", []))
                            engine.save_rules(tips=new_tips, preferences=new_prefs, view=v_name)
                            if promoted_to_shared:
                                for src_v in keep_views:
                                    if src_v in ("agy_only", "codex_only"):
                                        src_rules = engine.get_rules(src_v)
                                        src_filtered = [x for x in src_rules.get(section, []) if bullet_key(x) != keep_key]
                                        engine.save_rules(
                                            tips=src_filtered if section == "tips" else list(src_rules.get("tips", [])),
                                            preferences=src_filtered if section == "preferences" else list(src_rules.get("preferences", [])),
                                            view=src_v,
                                        )
                            removed_from = v_name
                            break
                    if removed_from is None:
                        self._reply(409, {"error": "待移除的重复规则已不存在，请刷新后重试。"})
                        return
                    synced = sync_current_instructions(engine, state, cur_cfg) if data.get("sync", True) else []
                self._reply(200, {
                    "status": "ok",
                    "removed_from": removed_from,
                    "promoted_to_shared": promoted_to_shared,
                    "section": section,
                    "synced_targets": synced,
                    "audit": engine.audit_hierarchy(),
                })
                return
            if method == "POST" and parts == ["api", "sessions", "ignore"]:
                if not isinstance(data.get("ignored"), bool) or not str(data.get("session_key", "")).strip():
                    raise ValueError("session_key and boolean ignored are required")
                session_key = str(data["session_key"])
                ignored = data["ignored"]
                result = state.set_ignored(session_key, ignored=ignored, reason="ui")
                payload: dict[str, Any] = {"session": result}
                from ..pipelines.async_pipeline import purge_session_dirty
                try:
                    with state.lock("consolidate", timeout=1.5):
                        purge_session_dirty(state, engine, session_key)
                    payload["purge_deferred"] = False
                except (TimeoutError, BlockingIOError):
                    payload["purge_deferred"] = True
                self._reply(200, payload)
                return
            if method == "POST" and len(parts) == 3 and parts[:2] == ["api", "actions"]:
                action = parts[2]
                if action not in action_names:
                    self._reply(404, {"error": "not found"})
                    return
                with actions_lock:
                    cur_state = action_states[action]
                    if cur_state["running"]:
                        if action in parameterized_actions:
                            self._reply(409, {"error": "同类任务正在执行中，请稍候完成后再试。"})
                            return
                        cur_state["waiters"] = int(cur_state.get("waiters") or 0) + 1
                        wait_event = action_events.get(action)
                        run_state = cur_state
                        ev = None
                    else:
                        nonlocal action_seq
                        action_seq += 1
                        run_id = int(time.time() * 1000) * 1000 + (action_seq % 1000)
                        wait_event = None
                        ev = threading.Event()
                        action_events[action] = ev
                        run_state = {
                            "action": action,
                            "running": True,
                            "run_id": run_id,
                            "started_at": time.time(),
                            "finished_at": None,
                            "status": "running",
                            "result": None,
                            "error": None,
                            "waiters": 0,
                        }
                        action_states[action] = run_state
                if wait_event is not None:
                    wait_event.wait()
                    with actions_lock:
                        done_state = dict(run_state)
                    if done_state.get("status") == "error":
                        raise RuntimeError(done_state.get("error") or "action failed")
                    self._reply(200, done_state.get("result") or {"status": "ok"})
                    return
                try:
                    result = _execute_action(action, data)
                except Exception as exc:
                    with actions_lock:
                        run_state.update(
                            running=False,
                            finished_at=time.time(),
                            status="error",
                            result=None,
                            error=str(exc),
                        )
                        if ev is not None:
                            ev.set()
                    raise
                with actions_lock:
                    run_state.update(
                        running=False,
                        finished_at=time.time(),
                        status="ok",
                        result=result,
                        error=None,
                    )
                    if ev is not None:
                        ev.set()
                self._reply(200, result)
                return
            self._reply(404, {"error": "not found"})

        def _dispatch(self) -> None:
            try:
                self._route()
            except (BrokenPipeError, ConnectionResetError):
                return
            except (ValueError, TypeError, json.JSONDecodeError) as exc:
                try:
                    self._reply(400, {"error": str(exc)})
                except (BrokenPipeError, ConnectionResetError):
                    return
            except Exception as exc:
                try:
                    self._reply(500, {"error": str(exc)})
                except (BrokenPipeError, ConnectionResetError):
                    return

        do_GET = do_POST = do_PUT = do_DELETE = _dispatch

    return _LocalThreadingHTTPServer(("127.0.0.1", port), Handler)


def probe_running_ui(port: int, memory_home: str | Path | None = None) -> bool:
    import urllib.request

    if port <= 0:
        return False
    home = resolve_memory_home(memory_home)
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}/api/stats",
        headers={"Host": f"127.0.0.1:{port}"},
    )
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=1.5) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        return Path(data.get("memory_home", "")).resolve() == home.resolve()
    except (OSError, ValueError, TypeError):
        return False


def serve_ui(*, memory_home: str | Path | None = None, port: int = 0,
             open_browser: bool = True, config: Any = None) -> None:
    if port > 0 and probe_running_ui(port, memory_home):
        url = f"http://127.0.0.1:{port}/"
        print(f"TriMemory already running: {url}", flush=True)
        if open_browser:
            webbrowser.open(url)
        return
    server = create_ui_server(memory_home=memory_home, port=port, config=config)
    url = f"http://127.0.0.1:{server.server_address[1]}/"
    print(f"TriMemory: {url} (Ctrl-C to stop)", flush=True)
    if open_browser:
        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
