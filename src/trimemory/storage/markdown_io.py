from __future__ import annotations

import json
import re
import shutil
import sqlite3
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ..models import MemoryRecord, VALID_APPLICABILITIES
from ..rules import section_bounds, split_rule_blocks
from .state import _atomic_text


_CLIENT_EXCLUDED_TAG = {"agy": "codex_only", "codex": "agy_only"}
_TAG_IN_PARENS_RE = re.compile(r"^[(\uff08]\s*`?(agy_only|codex_only)`?\s*(?:[)\uff09]|[,，;；:：\s—\-])")
_AUTO_BACKUP_DIR_RE = re.compile(r"^(?:pre-restore-|(?:[A-Za-z0-9_.-]+-)?)?((?:19|20)\d{6}T\d{6}Z)-[0-9a-f]{8}$")
_LEGACY_META_LEAD_RE = re.compile(
    r"^(?:source_client|antigravity_conversation_id|thread_id|cwd|updated_at|created_at):\s*\S+"
)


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


__all__ = [
    "_AUTO_BACKUP_DIR_RE",
    "_CLIENT_EXCLUDED_TAG",
    "_LEGACY_META_LEAD_RE",
    "_TAG_IN_PARENS_RE",
    "_applicability",
    "_atomic_text",
    "_filter_whats_in_memory",
    "_get_task_group_meta",
    "_has_excluded_client_tag",
    "_has_unstripped_frontmatter",
    "_index_backup_stamp",
    "_parse_filename_iso_timestamp",
    "_parse_markdown",
    "_parse_markdown_headings",
    "_preserve_group_status",
    "_prune_auto_backups",
    "_prune_index_backups",
    "_replace_section",
    "_safe_bool_int",
    "_safe_int",
    "_safe_opt_int",
    "_split_bullet_label",
    "_split_frontmatter",
    "_split_top_level_items",
    "_strip_frontmatter_summary",
    "_task_group_metadata",
    "_upgrade_applicability_default",
]
