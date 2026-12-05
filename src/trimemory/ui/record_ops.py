from __future__ import annotations

import hashlib
import json
from pathlib import Path
import re
import time
from typing import Any

from ..models import MemoryRecord, VALID_APPLICABILITIES, VALID_CATEGORIES
from ..storage.record_edit import edit_record as _edit_record, require_managed_record as _require_managed_record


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
    content = {
        key: data[key]
        for key in (
            "id", "title", "summary", "raw_memory", "workspace", "tags", "category",
            "applicability", "is_active", "clean_status", "source_file", "source_sha256",
        )
    }
    return {**data, "version": _content_version(content)}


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
