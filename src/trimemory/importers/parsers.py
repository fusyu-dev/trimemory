from __future__ import annotations

import json
from pathlib import Path
import re
from typing import Any

from ..adapters.base import sanitize_secrets
from .specs import (
    ImportItem,
    MAX_FILE_BYTES,
    MAX_UPLOAD_FILES,
    MAX_UPLOAD_TOTAL_BYTES,
    SOURCE_SPECS_BY_ID,
    _VALID_IMPORT_CATEGORIES,
    _body_fingerprint,
    _content_fingerprint,
    _deterministic_import_id,
    _is_sensitive_path,
    _merge_tags,
    _normalize_applicability,
    _normalize_category,
    _strip_managed_blocks,
)


def _safe_read_text(path: Path, *, root: Path | None = None, max_bytes: int = MAX_FILE_BYTES) -> tuple[str | None, str | None]:
    if _is_sensitive_path(path):
        return None, f"skipped sensitive file: {path.name}"
    try:
        resolved = path.resolve()
    except OSError as exc:
        return None, f"cannot resolve {path}: {exc}"
    if root is not None:
        try:
            root_resolved = root.resolve()
            resolved.relative_to(root_resolved)
        except (OSError, ValueError):
            return None, f"skipped symlink escaping root: {path.name}"
    try:
        st = resolved.stat()
    except OSError as exc:
        return None, f"cannot stat {path}: {exc}"
    if not resolved.is_file():
        return None, None
    if st.st_size == 0:
        return None, None
    if st.st_size > max_bytes:
        return None, f"skipped oversized file ({st.st_size} bytes > {max_bytes}): {path.name}"
    try:
        raw = resolved.read_bytes()
    except OSError as exc:
        return None, f"cannot read {path}: {exc}"
    if b"\x00" in raw:
        return None, f"skipped binary file: {path.name}"
    text = raw.decode("utf-8", errors="replace").lstrip("\ufeff")
    if not text.strip():
        return None, None
    return text, None


def _parse_yaml_frontmatter(text: str) -> tuple[dict[str, Any], str]:
    normalized = (text or "").replace("\r\n", "\n").replace("\r", "\n")
    m = re.match(r"^---\n(.*?)\n---(?:\n|\Z)", normalized, flags=re.DOTALL)
    if not m:
        return {}, normalized
    head = m.group(1)
    body = normalized[m.end():].lstrip("\n")
    meta: dict[str, Any] = {}
    lines = head.splitlines()
    idx = 0
    while idx < len(lines):
        line = lines[idx]
        if not line.strip() or line.lstrip().startswith("#"):
            idx += 1
            continue
        kv = re.match(r"^([A-Za-z0-9_-]+)\s*:\s*(.*)$", line)
        if not kv:
            idx += 1
            continue
        key = kv.group(1).strip().lower()
        val = kv.group(2).strip()
        if val in (">", ">-", "|", "|-"):
            block_lines: list[str] = []
            idx += 1
            while idx < len(lines) and (lines[idx].startswith((" ", "\t")) or not lines[idx].strip()):
                block_lines.append(lines[idx].strip())
                idx += 1
            joiner = "\n" if val.startswith("|") else " "
            meta[key] = joiner.join(part for part in block_lines if part).strip()
            continue
        if not val:
            list_items: list[str] = []
            idx += 1
            while idx < len(lines) and re.match(r"^\s*-\s+(.+)$", lines[idx]):
                item_m = re.match(r"^\s*-\s+(.+)$", lines[idx])
                if item_m:
                    list_items.append(item_m.group(1).strip().strip("\"'"))
                idx += 1
            meta[key] = list_items if list_items else ""
            continue
        if val.startswith("[") and val.endswith("]"):
            inner = val[1:-1].strip()
            meta[key] = [x.strip().strip("\"'") for x in inner.split(",") if x.strip()] if inner else []
        elif val.lower() in ("true", "false"):
            meta[key] = val.lower() == "true"
        else:
            if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
                val = val[1:-1]
            meta[key] = val
        idx += 1
    return meta, body


def _extract_title_and_clean_body(body: str, meta: dict[str, Any], fallback_title: str) -> tuple[str, str]:
    clean = body.strip()
    meta_title = str(meta.get("name") or meta.get("title") or "").strip()
    h1_match = re.match(r"^#\s+(.+?)\s*(?:\n+|$)", clean)
    if h1_match:
        h1_title = h1_match.group(1).strip()
        rest = clean[h1_match.end():].strip()
        title = meta_title or h1_title or fallback_title
        return title[:160], (rest or clean)
    title = meta_title or str(meta.get("description") or "").strip()[:100] or fallback_title
    return title[:160], clean


def _decode_claude_project_dir(encoded: str) -> str:
    """Decode Claude Code's `-Users-alice-my-app` folder name via greedy filesystem matching."""
    raw = (encoded or "").strip()
    if not raw.startswith("-"):
        return ""
    tokens = [t for t in raw.lstrip("-").split("-") if t]
    if not tokens:
        return ""
    cur = Path("/")
    i = 0
    n = len(tokens)
    while i < n:
        matched_end = -1
        for end in range(n, i, -1):
            segment = "-".join(tokens[i:end])
            candidate = cur / segment
            try:
                if candidate.exists():
                    cur = candidate
                    matched_end = end
                    break
            except OSError:
                continue
        if matched_end < 0:
            # Also try dot-prefixed hidden directory segment (e.g. `.config`)
            for end in range(n, i, -1):
                segment = "." + "-".join(tokens[i:end])
                candidate = cur / segment
                try:
                    if candidate.exists():
                        cur = candidate
                        matched_end = end
                        break
                except OSError:
                    continue
        if matched_end < 0:
            return ""
        i = matched_end
    return str(cur) if str(cur) != "/" else ""


def _is_pure_markdown_index(body: str, sibling_names: set[str]) -> bool:
    """Return True when a MEMORY.md file only lists links to sibling markdown files."""
    if not sibling_names:
        return False
    link_re = re.compile(r"^\s*[-*+]\s+\[[^\]]+\]\(([^)]+)\)")
    non_empty = 0
    sibling_links = 0
    for line in body.splitlines():
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        non_empty += 1
        lm = link_re.match(line)
        if lm:
            target_name = Path(lm.group(1).strip()).name
            if target_name in sibling_names:
                sibling_links += 1
    return non_empty > 0 and sibling_links == non_empty


def _make_item(
    *,
    source_id: str,
    source_key: str,
    origin_label: str,
    title: str,
    body: str,
    category: str,
    workspace: str = "",
    applicability: str = "universal",
    tags: list[str] | None = None,
) -> ImportItem | None:
    clean_body = sanitize_secrets((body or "").strip())
    if not clean_body:
        return None
    clean_title = sanitize_secrets((title or "").strip()) or "Imported Memory"
    clean_title = re.sub(r"\s+", " ", clean_title)[:160]
    cat = _normalize_category(category)
    app = _normalize_applicability(applicability)
    rec_id = _deterministic_import_id(source_id, source_key)
    fp = _content_fingerprint(clean_title, clean_body)
    return ImportItem(
        record_id=rec_id,
        source_id=source_id,
        source_key=source_key,
        origin_label=origin_label,
        title=clean_title,
        body=clean_body,
        category=cat,
        workspace=(workspace or "").strip(),
        applicability=app,
        tags=_merge_tags(source_id, tags or []),
        content_sha256=fp,
    )


def _parse_markdown_file_item(
    file_path: Path,
    *,
    source_id: str,
    root: Path | None,
    default_category: str,
    workspace: str,
    applicability: str,
    extra_tags: list[str] | None = None,
    strip_managed: bool = True,
    source_key_prefix: str = "",
) -> tuple[ImportItem | None, str | None]:
    text, warn = _safe_read_text(file_path, root=root)
    if text is None:
        return None, warn
    meta, body = _parse_yaml_frontmatter(text)
    if strip_managed:
        body = _strip_managed_blocks(body)
    if not body.strip():
        return None, warn

    stem = file_path.stem
    if file_path.name.lower() == "skill.md":
        stem = file_path.parent.name
    fallback_title = stem.replace("-", " ").replace("_", " ").strip() or file_path.name
    title, clean_body = _extract_title_and_clean_body(body, meta, fallback_title)
    if not clean_body.strip():
        return None, warn

    # Map known frontmatter metadata cleanly
    cat = default_category
    fm_type = str(meta.get("type") or meta.get("category") or "").strip().lower()
    if fm_type in _VALID_IMPORT_CATEGORIES:
        cat = fm_type
    elif fm_type == "user":
        cat = "preference"
    elif fm_type == "feedback":
        cat = "tip"
    elif fm_type in ("project", "reference"):
        cat = "note"

    tags: list[str] = list(extra_tags or [])
    if fm_type == "reference":
        tags.append("reference")
    if isinstance(meta.get("tags"), list):
        tags.extend(str(t) for t in meta["tags"])
    if meta.get("alwaysapply") is True:
        tags.append("always-apply")
    globs_val = meta.get("globs")
    if isinstance(globs_val, str) and globs_val.strip():
        clean_body = f"Globs: `{globs_val.strip()}`\n\n" + clean_body
    desc_val = str(meta.get("description") or "").strip()
    if desc_val and desc_val.lower() not in clean_body[:240].lower() and desc_val != title:
        clean_body = f"> {desc_val}\n\n" + clean_body

    eff_ws = str(meta.get("workspace") or meta.get("cwd") or workspace or "").strip()
    eff_app = _normalize_applicability(str(meta.get("applicability") or applicability or "universal"))

    try:
        rel_key = str(file_path.resolve().relative_to(root.resolve())) if root else str(file_path.resolve())
    except (OSError, ValueError):
        rel_key = str(file_path.resolve())
    source_key = f"{source_key_prefix}{rel_key}" if source_key_prefix else rel_key
    origin_label = str(file_path)
    item = _make_item(
        source_id=source_id,
        source_key=source_key,
        origin_label=origin_label,
        title=title,
        body=clean_body,
        category=cat,
        workspace=eff_ws,
        applicability=eff_app,
        tags=tags,
    )
    return item, warn


def _split_markdown_by_headings(text: str, *, min_level: int = 1, max_level: int = 3) -> list[tuple[str, str]]:
    """Split markdown text on headings outside fenced code blocks."""
    lines = (text or "").replace("\r\n", "\n").splitlines()
    sections: list[tuple[str, list[str]]] = []
    cur_title = ""
    cur_lines: list[str] = []
    in_fence = False
    fence_char = ""
    heading_re = re.compile(rf"^(#{{{min_level},{max_level}}})\s+(.+?)\s*$")
    for line in lines:
        stripped = line.lstrip()
        if stripped.startswith(("```", "~~~")):
            ch = stripped[0]
            if not in_fence:
                in_fence = True
                fence_char = ch
            elif ch == fence_char:
                in_fence = False
                fence_char = ""
            cur_lines.append(line)
            continue
        if not in_fence:
            hm = heading_re.match(line)
            if hm:
                if cur_title or any(l.strip() for l in cur_lines):
                    sections.append((cur_title, cur_lines))
                cur_title = hm.group(2).strip()
                cur_lines = []
                continue
        cur_lines.append(line)
    if cur_title or any(l.strip() for l in cur_lines):
        sections.append((cur_title, cur_lines))
    out: list[tuple[str, str]] = []
    for title, body_lines in sections:
        body = "\n".join(body_lines).strip()
        if body:
            out.append((title, body))
    return out


def _split_bullet_items(text: str) -> list[str]:
    """Split top-level bullet or numbered items, preserving indented continuations."""
    lines = (text or "").replace("\r\n", "\n").splitlines()
    bullet_re = re.compile(r"^(?:[-*+•▪◦]|\d+[.)])\s+(.+)$")
    items: list[str] = []
    cur: list[str] = []
    for line in lines:
        m = bullet_re.match(line)
        if m:
            if cur:
                joined = "\n".join(cur).strip()
                if joined:
                    items.append(joined)
            cur = [m.group(1).strip()]
        elif cur and (line.startswith(("  ", "\t")) or not line.strip()):
            if line.strip():
                cur.append(line.rstrip())
        elif line.strip():
            if cur:
                joined = "\n".join(cur).strip()
                if joined:
                    items.append(joined)
                cur = []
            items.append(line.strip())
    if cur:
        joined = "\n".join(cur).strip()
        if joined:
            items.append(joined)
    return [x for x in items if x.strip()]


def _extract_json_memory_entries(raw: Any) -> list[dict[str, Any]]:
    """Extract normalized memory entries from ChatGPT / Claude / generic JSON exports."""
    rows: list[Any] = []
    if isinstance(raw, list):
        rows = raw
    elif isinstance(raw, dict):
        for key in ("memories", "items", "records", "facts", "saved_info", "notes", "entries", "data"):
            val = raw.get(key)
            if isinstance(val, list):
                rows = val
                break
        if not rows:
            # Handle single memory object or dict of key -> string/list
            if any(k in raw for k in ("content", "memory", "text", "body", "summary", "fact")):
                rows = [raw]
            else:
                for k, v in raw.items():
                    if isinstance(v, str) and v.strip():
                        rows.append({"title": str(k), "body": v.strip()})
                    elif isinstance(v, list):
                        for item in v:
                            if isinstance(item, str) and item.strip():
                                rows.append({"title": str(k), "body": item.strip()})
                            elif isinstance(item, dict):
                                rows.append(item)
    entries: list[dict[str, Any]] = []
    for row in rows:
        if isinstance(row, str) and row.strip():
            entries.append({"body": row.strip()})
        elif isinstance(row, dict):
            body = ""
            for bkey in ("body", "content", "memory", "summary", "text", "fact", "value", "description", "instruction"):
                val = row.get(bkey)
                if isinstance(val, str) and val.strip():
                    body = val.strip()
                    break
            if not body:
                continue
            title = str(row.get("title") or row.get("name") or "").strip()
            cat = str(row.get("category") or row.get("type") or "").strip()
            ws = str(row.get("workspace") or row.get("cwd") or "").strip()
            raw_tags = row.get("tags")
            tags = [str(t).strip() for t in raw_tags if str(t).strip()] if isinstance(raw_tags, list) else []
            entries.append({"title": title, "body": body, "category": cat, "workspace": ws, "tags": tags})
    return entries


def _short_title_from_text(text: str, fallback: str = "Imported Memory") -> str:
    first_line = next((ln.strip() for ln in (text or "").splitlines() if ln.strip()), "")
    first_line = re.sub(r"^(?:#{1,6}|[-*+•]|\d+[.)])\s+", "", first_line).strip()
    first_line = re.sub(r"\*\*([^*]+)\*\*", r"\1", first_line)
    if not first_line:
        return fallback
    if len(first_line) <= 72:
        return first_line
    # Trim cleanly at sentence/clause boundary if available
    for sep in ("。", ". ", "：", ": ", "；", "; "):
        pos = first_line.find(sep)
        if 8 <= pos <= 72:
            return first_line[:pos].strip()
    return first_line[:69].rstrip() + "…"


def parse_exported_text(
    text: str,
    *,
    source_id: str = "generic_text",
    origin_label: str = "pasted-text",
    split_mode: str = "auto",
    default_category: str = "",
    default_workspace: str = "",
    default_applicability: str = "universal",
    extra_tags: list[str] | None = None,
) -> tuple[list[ImportItem], list[str]]:
    """Parse pasted or exported text/Markdown/JSON into normalized ImportItems."""
    warnings: list[str] = []
    raw_text = (text or "").strip()
    if not raw_text:
        return [], warnings

    spec = SOURCE_SPECS_BY_ID.get(source_id)
    base_cat = _normalize_category(default_category or (spec.default_category if spec else "note"))
    app = _normalize_applicability(default_applicability)
    mode = (split_mode or "auto").strip().lower()
    if mode not in ("auto", "single", "headings", "bullets"):
        mode = "auto"

    items: list[ImportItem] = []

    # 1. Try JSON parsing first when text looks like JSON
    if raw_text[0] in ("{", "["):
        try:
            parsed_json = json.loads(raw_text)
        except ValueError:
            parsed_json = None
        if parsed_json is not None:
            entries = _extract_json_memory_entries(parsed_json)
            for idx, entry in enumerate(entries):
                body = entry["body"]
                title = entry.get("title") or _short_title_from_text(body, f"Imported #{idx + 1}")
                cat = _normalize_category(entry.get("category") or "", fallback=base_cat)
                ws = entry.get("workspace") or default_workspace
                key_hash = _body_fingerprint(f"{title}\n{body}")[:16]
                it = _make_item(
                    source_id=source_id,
                    source_key=f"json:{key_hash}",
                    origin_label=f"{origin_label} [#{idx + 1}]",
                    title=title,
                    body=body,
                    category=cat,
                    workspace=ws,
                    applicability=app,
                    tags=[*(extra_tags or []), *(entry.get("tags") or [])],
                )
                if it:
                    items.append(it)
            if items:
                return items, warnings

    # 2. Strip frontmatter & TriMemory managed blocks for text/markdown inputs
    meta, body = _parse_yaml_frontmatter(raw_text)
    body = _strip_managed_blocks(body)
    if not body:
        return [], warnings

    fm_ws = str(meta.get("workspace") or meta.get("cwd") or default_workspace or "").strip()
    fm_tags = list(extra_tags or [])
    if isinstance(meta.get("tags"), list):
        fm_tags.extend(str(t) for t in meta["tags"])
    fm_cat = _normalize_category(str(meta.get("category") or meta.get("type") or ""), fallback=base_cat)

    # Decide effective split strategy
    effective_mode = mode
    if mode == "auto":
        heading_secs = _split_markdown_by_headings(body, min_level=1, max_level=3)
        titled_secs = [s for s in heading_secs if s[0]]
        if len(titled_secs) >= 2:
            effective_mode = "headings"
        else:
            non_empty_lines = [ln for ln in body.splitlines() if ln.strip()]
            bullet_re = re.compile(r"^(?:[-*+•▪◦]|\d+[.)])\s+\S")
            bullet_lines = [ln for ln in non_empty_lines if bullet_re.match(ln)]
            has_heading = any(ln.lstrip().startswith("#") for ln in non_empty_lines)
            if not has_heading and len(non_empty_lines) >= 2 and (len(bullet_lines) / max(1, len(non_empty_lines))) >= 0.65:
                effective_mode = "bullets"
            elif source_id in ("chatgpt", "claude_web", "gemini_app") and not has_heading and len(non_empty_lines) >= 3 and all(len(ln) <= 320 for ln in non_empty_lines):
                # ChatGPT / Gemini Saved Info copy-paste often comes as one fact per line without bullets.
                effective_mode = "bullets"
            else:
                effective_mode = "single"

    if effective_mode == "headings":
        sections = _split_markdown_by_headings(body, min_level=1, max_level=3)
        for idx, (sec_title, sec_body) in enumerate(sections):
            title = sec_title or _short_title_from_text(sec_body, f"Section #{idx + 1}")
            key_hash = _body_fingerprint(f"{title}\n{sec_body}")[:16]
            it = _make_item(
                source_id=source_id,
                source_key=f"sec:{key_hash}",
                origin_label=f"{origin_label} · {title[:40]}",
                title=title,
                body=sec_body,
                category=fm_cat,
                workspace=fm_ws,
                applicability=app,
                tags=fm_tags,
            )
            if it:
                items.append(it)
    elif effective_mode == "bullets":
        bullets = _split_bullet_items(body)
        for idx, entry in enumerate(bullets):
            title = _short_title_from_text(entry, f"Memory #{idx + 1}")
            key_hash = _body_fingerprint(entry)[:16]
            it = _make_item(
                source_id=source_id,
                source_key=f"item:{key_hash}",
                origin_label=f"{origin_label} [#{idx + 1}]",
                title=title,
                body=entry,
                category=fm_cat,
                workspace=fm_ws,
                applicability=app,
                tags=fm_tags,
            )
            if it:
                items.append(it)
    else:
        fallback = Path(origin_label).stem if "." in origin_label and "/" not in origin_label else _short_title_from_text(body)
        title, clean_body = _extract_title_and_clean_body(body, meta, fallback)
        key_hash = _body_fingerprint(f"{title}\n{clean_body}")[:16]
        it = _make_item(
            source_id=source_id,
            source_key=f"doc:{key_hash}",
            origin_label=origin_label,
            title=title,
            body=clean_body,
            category=fm_cat,
            workspace=fm_ws,
            applicability=app,
            tags=fm_tags,
        )
        if it:
            items.append(it)

    return items, warnings


def parse_uploaded_files(
    files: list[dict[str, Any]],
    *,
    source_id: str = "generic_text",
    split_mode: str = "auto",
    default_category: str = "",
    default_workspace: str = "",
    default_applicability: str = "universal",
    extra_tags: list[str] | None = None,
) -> tuple[list[ImportItem], list[str]]:
    """Parse browser-uploaded text/markdown/json files (sent as JSON {name, content})."""
    if not isinstance(files, list):
        raise ValueError("files must be a list")
    if len(files) > MAX_UPLOAD_FILES:
        raise ValueError(f"too many uploaded files (max {MAX_UPLOAD_FILES})")
    items: list[ImportItem] = []
    warnings: list[str] = []
    total_bytes = 0
    for idx, entry in enumerate(files):
        if not isinstance(entry, dict):
            continue
        name = Path(str(entry.get("name") or f"upload-{idx + 1}.md")).name
        content = str(entry.get("content") or "")
        size = len(content.encode("utf-8"))
        if size == 0:
            continue
        if size > MAX_FILE_BYTES:
            warnings.append(f"skipped oversized upload ({size} bytes): {name}")
            continue
        total_bytes += size
        if total_bytes > MAX_UPLOAD_TOTAL_BYTES:
            warnings.append(f"stopped after reaching total upload limit ({MAX_UPLOAD_TOTAL_BYTES} bytes)")
            break
        if _is_sensitive_path(Path(name)):
            warnings.append(f"skipped sensitive filename: {name}")
            continue
        file_split = split_mode
        if split_mode == "auto" and Path(name).suffix.lower() in (".md", ".markdown", ".mdc"):
            # Individual Markdown/MDC files are already discrete documents unless the user explicitly asks to split them.
            file_split = "single"
        file_items, file_warns = parse_exported_text(
            content,
            source_id=source_id,
            origin_label=name,
            split_mode=file_split,
            default_category=default_category,
            default_workspace=default_workspace,
            default_applicability=default_applicability,
            extra_tags=extra_tags,
        )
        items.extend(file_items)
        warnings.extend(file_warns)
    return items, warnings
