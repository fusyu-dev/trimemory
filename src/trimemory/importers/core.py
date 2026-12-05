from __future__ import annotations

from pathlib import Path
import re
from typing import Any

from ..adapters.base import sanitize_secrets
from ..config import resolve_memory_home
from ..models import MemoryRecord, VALID_APPLICABILITIES
from ..storage import StateManager, StorageEngine
from .parsers import (
    _decode_claude_project_dir,
    _extract_json_memory_entries,
    _extract_title_and_clean_body,
    _is_pure_markdown_index,
    _make_item,
    _parse_markdown_file_item,
    _parse_yaml_frontmatter,
    _safe_read_text,
    _short_title_from_text,
    _split_bullet_items,
    _split_markdown_by_headings,
    parse_exported_text,
    parse_uploaded_files,
)
from .scanners import (
    _SCANNER_DISPATCH,
    _infer_repo_workspace,
    _is_inside_dir,
    _scan_claude_code,
    _scan_cline,
    _scan_codex,
    _scan_cursor,
    _scan_local_source,
    _scan_markdown_folder,
    _scan_opencode,
    _scan_windsurf,
    _sync_target_paths,
)
from .specs import (
    ImportItem,
    ImportSourceSpec,
    LOCAL_SOURCE_IDS,
    MAX_FILE_BYTES,
    MAX_SCAN_FILES,
    MAX_UPLOAD_FILES,
    MAX_UPLOAD_TOTAL_BYTES,
    PASTE_SOURCE_IDS,
    SOURCES,
    SOURCE_SPECS,
    SOURCE_SPECS_BY_ID,
    _ALLOWED_HIDDEN_RULE_DIRS,
    _ALLOWED_HIDDEN_RULE_FILES,
    _MANAGED_BLOCK_PATTERNS,
    _SENSITIVE_DIR_NAMES,
    _SENSITIVE_FILE_NAMES,
    _SENSITIVE_FILE_SUFFIXES,
    _SKIP_DIR_NAMES,
    _SOURCE_MAP,
    _TEXT_EXTS,
    _VALID_IMPORT_CATEGORIES,
    _body_fingerprint,
    _content_fingerprint,
    _deterministic_import_id,
    _is_sensitive_path,
    _merge_tags,
    _norm_content_for_hash,
    _normalize_applicability,
    _normalize_category,
    _slugify,
    _strip_managed_blocks,
)


def _annotate_existing_status(items: list[ImportItem], home: Path) -> list[ImportItem]:
    """Compare candidate items read-only against existing active records for idempotency."""
    existing_by_id: dict[str, MemoryRecord] = {}
    existing_body_hashes: dict[str, str] = {}

    db_file = home / "storage" / "memory.sqlite"
    if db_file.is_file():
        engine = StorageEngine(memory_home=home, read_only=True)
        offset = 0
        while True:
            page = engine.list_records(status="active", limit=250, offset=offset)
            for rec in page:
                existing_by_id[rec.id] = rec
                if rec.category != "task_group":
                    bh = _body_fingerprint(rec.summary)
                    existing_body_hashes.setdefault(bh, rec.id)
            if len(page) < 250:
                break
            offset += len(page)

    seen_batch_ids: set[str] = set()
    seen_batch_bodies: set[str] = set()
    deduped: list[ImportItem] = []

    for item in items:
        if item.record_id in seen_batch_ids:
            continue
        seen_batch_ids.add(item.record_id)
        body_fp = _body_fingerprint(item.body)

        ex = existing_by_id.get(item.record_id)
        if ex is not None:
            ex_fp = _content_fingerprint(ex.title, ex.summary)
            item.existing_record_id = ex.id
            if ex_fp == item.content_sha256:
                item.import_status = "unchanged"
                item.selected = False
            else:
                item.import_status = "updated"
                item.selected = True
        elif body_fp in existing_body_hashes:
            item.import_status = "duplicate"
            item.existing_record_id = existing_body_hashes[body_fp]
            item.selected = False
        elif body_fp in seen_batch_bodies:
            item.import_status = "duplicate"
            item.selected = False
        else:
            item.import_status = "new"
            item.selected = True
        seen_batch_bodies.add(body_fp)
        deduped.append(item)

    return deduped


def detect_sources(
    *,
    memory_home: str | Path | None = None,
    user_home: str | Path | None = None,
    project_path: str | Path | None = None,
) -> dict[str, Any]:
    """Read-only probe of all supported local and export-based memory sources."""
    home = resolve_memory_home(memory_home)
    u_home = Path(user_home).expanduser().resolve() if user_home else Path.home().resolve()
    sync_targets = _sync_target_paths(home)
    proj = Path(project_path).expanduser().resolve() if project_path and str(project_path).strip() else None

    results: list[dict[str, Any]] = []
    total_detected_items = 0
    for spec in SOURCE_SPECS:
        entry = spec.to_dict()
        if spec.kind == "local":
            if spec.id == "markdown" and proj is None:
                entry.update(detected=False, item_count=0, file_count=0, detected_paths=[])
            else:
                items, _warns, paths = _scan_local_source(
                    spec.id,
                    home=home,
                    user_home=u_home,
                    custom_path=proj if spec.id == "markdown" else None,
                    sync_targets=sync_targets,
                )
                uniq_paths = list(dict.fromkeys(paths))
                entry.update(
                    detected=len(items) > 0,
                    item_count=len(items),
                    file_count=len(uniq_paths),
                    detected_paths=uniq_paths[:8],
                )
                total_detected_items += len(items)
        else:
            entry.update(detected=False, item_count=0, file_count=0, detected_paths=[])
        results.append(entry)

    return {
        "sources": results,
        "local_detected_count": sum(1 for r in results if r["kind"] == "local" and r["detected"]),
        "total_detected_items": total_detected_items,
    }


def preview_import(
    *,
    source: str,
    path: str | Path | None = None,
    text: str = "",
    files: list[dict[str, Any]] | None = None,
    split_mode: str = "auto",
    default_category: str = "",
    default_workspace: str = "",
    default_applicability: str = "universal",
    extra_tags: list[str] | None = None,
    memory_home: str | Path | None = None,
    user_home: str | Path | None = None,
) -> dict[str, Any]:
    """Read-only preview of importable items with secret redaction and dedupe status."""
    home = resolve_memory_home(memory_home)
    u_home = Path(user_home).expanduser().resolve() if user_home else Path.home().resolve()
    src = (source or "").strip().lower()
    if not src:
        raise ValueError("source is required")
    if src != "auto" and src not in SOURCE_SPECS_BY_ID:
        raise ValueError(f"unsupported import source: {source}")

    clean_path = Path(str(path).strip()) if path and str(path).strip() else None
    clean_tags = [str(t).strip() for t in (extra_tags or []) if str(t).strip()]
    sync_targets = _sync_target_paths(home)

    raw_items: list[ImportItem] = []
    warnings: list[str] = []

    if src == "auto":
        for local_id in LOCAL_SOURCE_IDS:
            if local_id == "markdown" and clean_path is None:
                continue
            s_items, s_warns, _ = _scan_local_source(
                local_id,
                home=home,
                user_home=u_home,
                custom_path=clean_path if local_id == "markdown" else None,
                sync_targets=sync_targets,
                default_category=default_category,
                default_workspace=default_workspace,
                default_applicability=default_applicability,
                extra_tags=clean_tags,
            )
            raw_items.extend(s_items)
            warnings.extend(s_warns)
    elif SOURCE_SPECS_BY_ID[src].kind == "local":
        if src == "markdown" and clean_path is None and not (text or "").strip() and not files:
            raise ValueError("path is required for markdown folder/file import")
        if clean_path is not None or src != "markdown":
            s_items, s_warns, _ = _scan_local_source(
                src,
                home=home,
                user_home=u_home,
                custom_path=clean_path,
                sync_targets=sync_targets,
                default_category=default_category,
                default_workspace=default_workspace,
                default_applicability=default_applicability,
                extra_tags=clean_tags,
            )
            raw_items.extend(s_items)
            warnings.extend(s_warns)
        if files:
            f_items, f_warns = parse_uploaded_files(
                files,
                source_id=src,
                split_mode=split_mode,
                default_category=default_category,
                default_workspace=default_workspace,
                default_applicability=default_applicability,
                extra_tags=clean_tags,
            )
            raw_items.extend(f_items)
            warnings.extend(f_warns)
        if (text or "").strip():
            t_items, t_warns = parse_exported_text(
                text,
                source_id=src,
                origin_label="pasted-markdown",
                split_mode=split_mode,
                default_category=default_category,
                default_workspace=default_workspace,
                default_applicability=default_applicability,
                extra_tags=clean_tags,
            )
            raw_items.extend(t_items)
            warnings.extend(t_warns)
    else:
        # Paste / exported text / uploaded files source
        if clean_path is not None:
            resolved_p = clean_path.expanduser().resolve()
            if resolved_p.is_file():
                file_txt, warn = _safe_read_text(resolved_p, root=resolved_p.parent)
                if warn:
                    warnings.append(warn)
                if file_txt:
                    p_items, p_warns = parse_exported_text(
                        file_txt,
                        source_id=src,
                        origin_label=str(resolved_p),
                        split_mode=split_mode,
                        default_category=default_category,
                        default_workspace=default_workspace,
                        default_applicability=default_applicability,
                        extra_tags=clean_tags,
                    )
                    raw_items.extend(p_items)
                    warnings.extend(p_warns)
            else:
                warnings.append(f"file not found: {resolved_p}")
        if files:
            f_items, f_warns = parse_uploaded_files(
                files,
                source_id=src,
                split_mode=split_mode,
                default_category=default_category,
                default_workspace=default_workspace,
                default_applicability=default_applicability,
                extra_tags=clean_tags,
            )
            raw_items.extend(f_items)
            warnings.extend(f_warns)
        if (text or "").strip():
            t_items, t_warns = parse_exported_text(
                text,
                source_id=src,
                origin_label=f"{src}-paste",
                split_mode=split_mode,
                default_category=default_category,
                default_workspace=default_workspace,
                default_applicability=default_applicability,
                extra_tags=clean_tags,
            )
            raw_items.extend(t_items)
            warnings.extend(t_warns)

    annotated = _annotate_existing_status(raw_items, home)
    counts = {
        "total": len(annotated),
        "new": sum(1 for x in annotated if x.import_status == "new"),
        "updated": sum(1 for x in annotated if x.import_status == "updated"),
        "unchanged": sum(1 for x in annotated if x.import_status == "unchanged"),
        "duplicate": sum(1 for x in annotated if x.import_status == "duplicate"),
        "selected_default": sum(1 for x in annotated if x.selected),
    }
    return {
        "source": src,
        "items": [x.to_dict() for x in annotated],
        "counts": counts,
        "warnings": list(dict.fromkeys(warnings)),
    }


def execute_import(
    items: list[dict[str, Any] | ImportItem],
    *,
    memory_home: str | Path | None = None,
    create_backup: bool = True,
    force_unchanged: bool = False,
    run_consolidate: bool = False,
    config: Any = None,
) -> dict[str, Any]:
    """Atomically write selected ImportItems into L2 storage (with optional pre-backup & consolidation)."""
    if not isinstance(items, list):
        raise ValueError("items must be a list")

    home = resolve_memory_home(memory_home)
    engine = StorageEngine(memory_home=home)
    state = StateManager(memory_home=home)
    engine.ensure_seed_files()

    prepared: list[dict[str, Any]] = []
    skipped = 0

    for raw in items:
        row = raw.to_dict() if isinstance(raw, ImportItem) else (dict(raw) if isinstance(raw, dict) else None)
        if row is None:
            continue
        if row.get("selected") is False:
            skipped += 1
            continue
        title = sanitize_secrets(str(row.get("title") or "").strip())
        body = sanitize_secrets(str(row.get("body") or row.get("summary") or "").strip())
        if not title or not body:
            skipped += 1
            continue
        source_id = str(row.get("source_id") or row.get("source_agent") or "generic_text").strip().lower()
        if not re.fullmatch(r"[a-z0-9_-]{1,32}", source_id):
            source_id = "generic_text"
        category = str(row.get("category") or "note").strip().lower()
        if category not in _VALID_IMPORT_CATEGORIES:
            raise ValueError(f"invalid import category: {category}")
        applicability = str(row.get("applicability") or "universal").strip().lower()
        if applicability not in VALID_APPLICABILITIES:
            raise ValueError(f"invalid applicability: {applicability}")
        workspace = str(row.get("workspace") or "").strip()
        raw_tags = row.get("tags")
        tags = _merge_tags(source_id, raw_tags if isinstance(raw_tags, list) else [])

        source_key = str(row.get("source_key") or "").strip()
        rec_id = str(row.get("record_id") or "").strip()
        if not rec_id or not re.fullmatch(r"import-[0-9a-f]{12}", rec_id):
            eff_key = source_key or _body_fingerprint(f"{title}\n{body}")[:16]
            rec_id = _deterministic_import_id(source_id, eff_key)
        fp = _content_fingerprint(title, body)
        prepared.append({
            "record_id": rec_id,
            "source_id": source_id,
            "title": title[:160],
            "body": body,
            "category": category,
            "workspace": workspace,
            "applicability": applicability,
            "tags": tags,
            "content_sha256": fp,
        })

    if not prepared:
        return {
            "status": "noop",
            "imported": 0,
            "updated": 0,
            "skipped": skipped,
            "backup": None,
            "records": [],
        }

    # Check if anything will actually change before creating a backup snapshot.
    will_write = force_unchanged
    if not will_write:
        for entry in prepared:
            ex_probe = engine.get_record(entry["record_id"])
            if ex_probe is None or ex_probe.is_active != 1 or _content_fingerprint(ex_probe.title, ex_probe.summary) != entry["content_sha256"]:
                will_write = True
                break
    if not will_write:
        return {
            "status": "noop",
            "imported": 0,
            "updated": 0,
            "skipped": skipped + len(prepared),
            "backup": None,
            "records": [],
        }

    # IMPORTANT: `create_backup` acquires all locks (`consolidate -> state -> storage -> consolidation`),
    # so it MUST run BEFORE entering `with state.lock("consolidate")` to avoid lock re-entry deadlock.
    backup_info: dict[str, Any] | None = None
    if create_backup:
        backup_info = engine.create_backup(label="pre-import")

    imported_count = 0
    updated_count = 0
    saved_records: list[dict[str, Any]] = []

    with state.lock("consolidate", timeout=15.0):
        for entry in prepared:
            existing = engine.get_record(entry["record_id"])
            if (
                existing is not None
                and existing.is_active == 1
                and existing.clean_status == "active"
                and not force_unchanged
                and _content_fingerprint(existing.title, existing.summary) == entry["content_sha256"]
            ):
                skipped += 1
                continue
            slug = _slugify(entry["title"], fallback=entry["record_id"])
            # Keep transcript_path="" so Stage-2 `_check_dirty_privacy` does not attempt live session-adapter lookup.
            rec = MemoryRecord(
                id=entry["record_id"],
                source_agent=entry["source_id"],
                slug=slug,
                category=entry["category"],
                title=entry["title"],
                workspace=entry["workspace"],
                tags=entry["tags"],
                summary=entry["body"],
                raw_memory=entry["body"],
                applicability=entry["applicability"],
                transcript_path="",
            )
            saved = engine.upsert_record(rec, mark_consolidated=False)
            if existing is not None:
                updated_count += 1
            else:
                imported_count += 1
            saved_records.append(saved.to_dict())

    consolidation_result: dict[str, Any] | None = None
    if run_consolidate and (imported_count + updated_count) > 0:
        from ..pipelines.async_pipeline import run_consolidate as _run_consolidate
        consolidation_result = _run_consolidate(memory_home=home, if_dirty=True, config=config)

    return {
        "status": "ok" if (imported_count + updated_count) > 0 else "noop",
        "imported": imported_count,
        "updated": updated_count,
        "skipped": skipped,
        "backup": (backup_info.get("destination") or backup_info.get("backup_dir")) if isinstance(backup_info, dict) else None,
        "records": saved_records,
        **({"consolidation": consolidation_result} if consolidation_result is not None else {}),
    }


__all__ = [
    "ImportItem",
    "ImportSourceSpec",
    "LOCAL_SOURCE_IDS",
    "MAX_FILE_BYTES",
    "MAX_SCAN_FILES",
    "MAX_UPLOAD_FILES",
    "MAX_UPLOAD_TOTAL_BYTES",
    "PASTE_SOURCE_IDS",
    "SOURCES",
    "SOURCE_SPECS",
    "SOURCE_SPECS_BY_ID",
    "detect_sources",
    "execute_import",
    "parse_exported_text",
    "parse_uploaded_files",
    "preview_import",
]
