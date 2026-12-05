from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import sqlite3
import stat
import time
import uuid
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator
from urllib.request import pathname2url

from ..config import resolve_memory_home
from ..hierarchy import parse_l1_groups, validate_l1_narratives
from ..models import ConsolidationPatch, MemoryRecord, SafetyGateError
from ..rules import bullet_key, section_bullets, section_rule_blocks
from .backup import BackupMixin
from .governance import GovernanceMixin
from .markdown_io import (
    _AUTO_BACKUP_DIR_RE,
    _CLIENT_EXCLUDED_TAG,
    _LEGACY_META_LEAD_RE,
    _TAG_IN_PARENS_RE,
    _applicability,
    _atomic_text,
    _filter_whats_in_memory,
    _get_task_group_meta,
    _has_excluded_client_tag,
    _has_unstripped_frontmatter,
    _index_backup_stamp,
    _parse_filename_iso_timestamp,
    _parse_markdown,
    _parse_markdown_headings,
    _preserve_group_status,
    _prune_auto_backups,
    _prune_index_backups,
    _replace_section,
    _safe_bool_int,
    _safe_int,
    _safe_opt_int,
    _split_bullet_label,
    _split_frontmatter,
    _split_top_level_items,
    _strip_frontmatter_summary,
    _task_group_metadata,
    _upgrade_applicability_default,
)
from .search import (
    SearchMixin,
    _CJK_BOUNDARY_RE,
    _CJK_CONNECTOR_RE,
    _CJK_SYNONYM_KEYS,
    _SYNONYM_GROUPS,
    _SYNONYM_MAP,
    _best_dense_snippet,
    _build_synonym_map,
    _expand_token_synonyms,
    _segment_search_tokens,
)
from .state import StateManager, resolve_record_session, session_source_path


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


def _upsert_sql(conn: sqlite3.Connection, record: MemoryRecord) -> None:
    values = [json.dumps(record.tags, ensure_ascii=False) if name == "tags" else getattr(record, name)
              for name in _COLUMNS]
    updates = ",".join(name + "=excluded." + name for name in _COLUMNS if name != "id")
    conn.execute("INSERT INTO memories(" + ",".join(_COLUMNS) + ") VALUES(" + ",".join("?" for _ in _COLUMNS) +
                 ") ON CONFLICT(id) DO UPDATE SET " + updates, values)


class StorageEngine(SearchMixin, BackupMixin, GovernanceMixin):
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
