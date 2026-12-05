from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import os
import re
import shutil
import sqlite3
import tempfile
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.request import pathname2url

from ..config import resolve_memory_home
from ..hierarchy import parse_l1_groups
from ..models import ConservationError, MemoryRecord
from ..storage import StateManager, StorageEngine
from ..rules import section_rule_blocks, split_rule_blocks
from ..storage.engine import _parse_filename_iso_timestamp, _parse_markdown
from ..storage.state import _atomic_text


def _is_sqlite_noise_rollout(slug: str, summary: str) -> bool:
    lowered = (slug or "").strip().lower()
    if re.search(r"(?:^|[-_])test[-_]response(?:[._-]|$)", lowered):
        return True
    if lowered.startswith("hello-world-automation"):
        return True
    if "5-hello-world" in (summary or "") and "Hello World" in (summary or ""):
        return True
    return False


def _snapshot_database(source: Path, dest: Path) -> None:
    """Read a consistent SQLite snapshot, including committed WAL transactions."""
    if not source.is_file():
        raise ConservationError("missing source database: " + str(source))
    uri = "file:" + pathname2url(str(source)) + "?mode=ro"
    def copy_snapshot(source_uri: str) -> None:
        src_conn = sqlite3.connect(source_uri, uri=True, timeout=10.0)
        try:
            dst_conn = sqlite3.connect(str(dest), timeout=10.0)
            try:
                src_conn.backup(dst_conn)
                if dst_conn.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                    raise sqlite3.DatabaseError("snapshot integrity check failed")
            finally:
                dst_conn.close()
        finally:
            src_conn.close()
    try:
        try:
            copy_snapshot(uri)
        except sqlite3.OperationalError:
            if Path(str(source) + "-wal").exists():
                raise
            for suffix in ("", "-wal", "-shm"):
                Path(str(dest) + suffix).unlink(missing_ok=True)
            copy_snapshot(uri + "&immutable=1")
            if Path(str(source) + "-wal").exists():
                raise sqlite3.OperationalError("concurrent WAL detected during immutable snapshot")
    except sqlite3.Error as exc:
        for suffix in ("", "-wal", "-shm"):
            Path(str(dest) + suffix).unlink(missing_ok=True)
        raise ConservationError("could not obtain consistent SQLite snapshot: " + str(source)) from exc


def _read_db(source: Path, temp: Path) -> dict[str, dict[str, Any]]:
    snapshot = temp / source.name
    _snapshot_database(source, snapshot)
    conn = sqlite3.connect(str(snapshot))
    conn.row_factory = sqlite3.Row
    try:
        return {str(row["thread_id"]): dict(row) for row in conn.execute("SELECT * FROM stage1_outputs")}
    finally:
        conn.close()


def _sections(text: str) -> tuple[str, dict[str, str]]:
    found = list(re.finditer(r"(?m)^## ([^\n]+)\s*\n", text))
    prefix = text[:found[0].start()] if found else text
    sections = {}
    for i, m in enumerate(found):
        end = found[i + 1].start() if i + 1 < len(found) else len(text)
        sections[m.group(1).strip()] = text[m.end():end]
    return prefix, sections


def _merge_summaries(texts: list[str]) -> str:
    prefix = ""
    sections: dict[str, str] = {}
    for text in texts:
        head, current = _sections(text)
        if not prefix:
            prefix = head
        for name, body in current.items():
            if name in ("General Tips", "User preferences"):
                if name not in sections:
                    lead, raw_blocks = split_rule_blocks(body)
                    dedup_blocks = list(dict.fromkeys(raw_blocks))
                    sections[name] = lead + "".join("- " + b.rstrip() + "\n" for b in dedup_blocks) + "\n"
                else:
                    lead, blocks = split_rule_blocks(sections[name])
                    extra_lead, extra = split_rule_blocks(body)
                    seen = set(blocks)
                    if extra_lead.strip() and extra_lead.strip() not in lead:
                        lead += extra_lead
                    for block in extra:
                        if block not in seen:
                            blocks.append(block)
                            seen.add(block)
                    sections[name] = lead + "".join("- " + b.rstrip() + "\n" for b in blocks) + "\n"
            elif name not in sections:
                sections[name] = body
            elif body.strip() and body.strip() not in sections[name]:
                sections[name] = sections[name].rstrip() + "\n\n" + body.lstrip()
    return prefix + "".join("## " + name + "\n" + body.rstrip() + "\n\n" for name, body in sections.items())


def _category(name: str, kind: str, text: str = "") -> str:
    lowered = name.lower()
    if kind == "rollout" and re.search(r"(?:^|[-_])test[-_]response(?:[._-]|$)", lowered):
        return "archive/test_responses"
    if kind == "note":
        if re.search(r"\d{4}-w\d{2}-memory-governance", lowered):
            return "archive/governance"
        # Short notes describing deleted scratch demonstrations are preserved in the archive.
        if ("compaction-test" in lowered or
                (len(text) < 2500 and "/scratch/" in text and "已删除" in text)):
            return "archive/scratch"
    return "rollouts" if kind == "rollout" else "notes"


def _title(text: str, fallback: str) -> str:
    match = re.search(r"(?m)^#\s+(.+)$", text)
    return match.group(1).strip() if match else fallback


def _legacy_state(path: Path | None) -> dict[str, Any]:
    if path is None:
        return {"conversations": {}}
    if not path.is_file():
        raise ConservationError("legacy state not found: " + str(path))
    raw = json.loads(path.read_text(encoding="utf-8"))
    conversations = raw.get("conversations")
    if not isinstance(conversations, dict):
        raise ConservationError("invalid legacy state")
    result = dict(raw)
    result["conversations"] = {}
    fields = {"lastExtractedAt": "last_extracted_mtime", "ignoredReason": "ignore_reason",
              "ignoreReason": "ignore_reason", "ignoredAt": "ignored_at", "unignoredAt": "unignored_at",
              "lastUpdatedAt": "last_updated_at", "transcriptPath": "source_path", "lastResult": "last_result",
              "lastNoteFile": "source_file"}
    for key, value in conversations.items():
        if not isinstance(value, dict):
            raise ConservationError("invalid legacy session state: " + str(key))
        entry = dict(value)
        for old, new in fields.items():
            if old in value:
                entry[new] = value[old]
        entry.setdefault("source_agent", "agy")
        if value.get("workspacePaths"):
            entry.setdefault("workspace", value["workspacePaths"][0])
        result["conversations"][key] = entry
    return result


def _target_has_rows(target: Path, temp: Path) -> bool:
    db = target / "storage/memory.sqlite"
    if not db.exists() or not db.stat().st_size:
        return False
    snapshot = temp / "existing.sqlite"
    _snapshot_database(db, snapshot)
    con = sqlite3.connect(str(snapshot))
    try:
        tables = {row[0] for row in con.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")}
        unknown = {name for name in tables if name not in ("memories", "pending_consolidations") and not name.startswith("memories_fts")}
        return bool(unknown or
                    ("memories" in tables and con.execute("SELECT 1 FROM memories LIMIT 1").fetchone()) or
                    ("pending_consolidations" in tables and con.execute("SELECT 1 FROM pending_consolidations LIMIT 1").fetchone()))
    finally:
        con.close()


@contextlib.contextmanager
def _target_locks(target: Path):
    state = StateManager(target)
    with contextlib.ExitStack() as stack:
        for name in ("consolidate", "state", "storage", "consolidation"):
            stack.enter_context(state.lock(name, timeout=30.0))
        yield


def _target_revision(target: Path, temp: Path, suffix: str) -> str:
    digest = hashlib.sha256()
    database = target / "storage/memory.sqlite"
    if database.is_file() and database.stat().st_size:
        snapshot = temp / ("target-revision-" + suffix + ".sqlite")
        _snapshot_database(database, snapshot)
        digest.update(snapshot.read_bytes())
    for name in ("index", "knowledge_base", "rollouts", "notes", "runbooks", "archive", "sync"):
        root = target / name
        if not root.is_dir():
            continue
        for path in sorted(root.rglob("*")):
            if not path.is_file() or path.is_symlink() or path.name.endswith(".lock"):
                continue
            if name == "sync" and path.relative_to(root).parts[0] == "logs":
                continue
            digest.update(str(path.relative_to(target)).encode("utf-8"))
            digest.update(path.read_bytes())
    return digest.hexdigest()


def migrate_from_codex(*, source_home: str | Path, target_home: str | Path | None = None,
                       legacy_state_path: str | Path | None = None, force_rebuild: bool = False) -> dict[str, Any]:
    target = resolve_memory_home(target_home)
    target.parent.mkdir(parents=True, exist_ok=True)
    lock_path = target.parent / ("." + target.name + ".migration.lock")
    with lock_path.open("a+") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        try:
            return _migrate_locked(source_home=source_home, target_home=target,
                                   legacy_state_path=legacy_state_path, force_rebuild=force_rebuild)
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def _migrate_locked(*, source_home: str | Path, target_home: str | Path,
                    legacy_state_path: str | Path | None, force_rebuild: bool) -> dict[str, Any]:
    source = Path(source_home).expanduser().resolve()
    target = resolve_memory_home(target_home)
    if source == target or source in target.parents or target in source.parents:
        raise ConservationError("source and target must be separate directory trees")
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".trimemory-migrate-", dir=str(target.parent)) as temp_name:
        temp = Path(temp_name)
        with _target_locks(target):
            if _target_has_rows(target, temp) and not force_rebuild:
                raise ConservationError("target database is not empty; pass force_rebuild to rebuild")
            initial_revision = _target_revision(target, temp, "initial")
        roots = [source / "memories", source / "memories_v2"]
        if not all(root.is_dir() for root in roots):
            raise ConservationError("both Codex memory directories are required")
        databases = [_read_db(source / name, temp) for name in ("memories_1.sqlite", "memories_v2_1.sqlite")]
        stage = temp / "target"
        engine = StorageEngine(stage)
        imported_at = int(time.time())
        summaries = []
        for index, root in enumerate(roots, 1):
            path = root / "memory_summary.md"
            if not path.is_file():
                raise ConservationError("missing source summary: " + str(path))
            text = path.read_text(encoding="utf-8")
            summaries.append(text)
            shutil.copyfile(path, stage / ("archive/governance/source-v%d-memory_summary.md" % index))
        merged = _merge_summaries(summaries)
        handbook_path = roots[0] / "MEMORY.md"
        if not handbook_path.is_file():
            raise ConservationError("missing v1 MEMORY.md")
        handbook = handbook_path.read_text(encoding="utf-8")
        _atomic_text(stage / "index/memory_summary.md", merged)
        _atomic_text(stage / "knowledge_base/memory.md", handbook)
        raw_memories = roots[0] / "raw_memories.md"
        if raw_memories.is_file():
            shutil.copyfile(raw_memories, stage / "knowledge_base/raw_memories.md")
        tips, preferences = section_rule_blocks(merged, "General Tips"), section_rule_blocks(merged, "User preferences")
        _atomic_text(stage / "index/general_tips.json", json.dumps(tips, ensure_ascii=False, indent=2) + "\n")
        _atomic_text(stage / "index/user_preferences.json", json.dumps(preferences, ensure_ascii=False, indent=2) + "\n")
        legacy = _legacy_state(Path(legacy_state_path).expanduser().resolve() if legacy_state_path else None)
        StateManager(stage).save(legacy)

        # v2 wins filename collisions; the other bytes remain available in the archive.
        copied: list[tuple[Path, Path, str]] = []
        active_files: dict[str, list[Path]] = {"rollouts": [], "notes": []}
        for kind, subdir in (("rollout", "rollout_summaries"), ("note", "extensions/ad_hoc/notes")):
            for generation in (1, 0):
                directory = roots[generation] / subdir
                if not directory.exists():
                    continue
                for path in sorted(directory.glob("*.md")):
                    category = _category(path.name, kind, path.read_text(encoding="utf-8") if kind == "note" else "")
                    destination = stage / category / path.name
                    if destination.exists():
                        dup_dir = stage / "archive/duplicates"
                        cand = dup_dir / ("v%d-%s" % (generation + 1, path.name))
                        if cand.exists():
                            cand = dup_dir / ("v%d-%s-%s" % (generation + 1, kind, path.name))
                        dup_idx = 2
                        while cand.exists():
                            cand = dup_dir / ("v%d-%s-%d-%s" % (generation + 1, kind, dup_idx, path.name))
                            dup_idx += 1
                        destination = cand
                    shutil.copyfile(path, destination)
                    copied.append((path, destination, category))
                    if destination.parent.name in active_files:
                        active_files[destination.parent.name].append(destination)

        # Keep supporting scripts and examples with each runbook, not just SKILL.md.
        retired = {"computer-use-reliability", "node-repl-browser-contract"}
        active_runbooks: list[Path] = []
        retired_runbooks: list[Path] = []
        runbook_copies: list[tuple[Path, Path]] = []
        for generation in (1, 0):
            root = roots[generation] / "skills"
            if not root.is_dir():
                continue
            for path in sorted(root.iterdir()):
                if not path.is_dir():
                    continue
                dest = stage / ("archive/retired_skills" if path.name in retired else "runbooks") / path.name
                if dest.exists():
                    dest = stage / "archive/duplicates" / ("v%d-skill-%s" % (generation + 1, path.name))
                shutil.copytree(path, dest)
                runbook_copies.append((path, dest))
                skill_file = dest / "SKILL.md"
                if skill_file.is_file():
                    if dest.parent == stage / "runbooks":
                        active_runbooks.append(skill_file)
                    elif dest.parent == stage / "archive/retired_skills":
                        retired_runbooks.append(skill_file)

        rollout_paths: dict[str, Path] = {}
        for path in active_files["rollouts"]:
            meta, _ = _parse_markdown(path.read_text(encoding="utf-8"))
            if meta.get("thread_id"):
                rollout_paths.setdefault(str(meta["thread_id"]), path)
        test_rollout_paths: dict[str, Path] = {}
        for _, path, _ in copied:
            if path.parent == stage / "archive/test_responses":
                meta, _ = _parse_markdown(path.read_text(encoding="utf-8"))
                if meta.get("thread_id"):
                    test_rollout_paths[str(meta["thread_id"])] = path
        expected_raw: dict[str, str] = {}
        expected_usage: dict[str, int | None] = {}
        raw_conflicts: list[dict[str, str]] = []
        raw_conflict_path = Path("archive/migration/raw_memory_conflicts.json")
        ids = set(databases[0]) | set(databases[1])
        for rid in sorted(ids):
            v1, v2 = databases[0].get(rid, {}), databases[1].get(rid, {})
            raw_v1, raw_v2 = v1.get("raw_memory") or "", v2.get("raw_memory") or ""
            raw = raw_v1 if raw_v1.strip() else (raw_v2 if raw_v2.strip() else raw_v1 or raw_v2)
            if raw_v1.strip() and raw_v2.strip() and raw_v1 != raw_v2:
                raw_conflicts.append({"thread_id": rid, "source": "v2", "raw_memory": raw_v2})
            v2_sum = v2.get("rollout_summary") or ""
            v1_sum = v1.get("rollout_summary") or ""
            summary = v2_sum if str(v2_sum).strip() else (v1_sum if str(v1_sum).strip() else (v2_sum or v1_sum))
            slug = v2.get("rollout_slug") or v1.get("rollout_slug") or rid
            generated = v1.get("generated_at") or v2.get("generated_at") or imported_at
            updated = max(v1.get("source_updated_at") or 0, v2.get("source_updated_at") or 0) or imported_at
            usages = [x for x in (v1.get("last_usage"), v2.get("last_usage")) if x is not None]
            last_usage = max(usages) if usages else None
            path = rollout_paths.get(rid) or test_rollout_paths.get(rid)
            is_fileless_noise = (
                path is None
                and str(slug) not in handbook
                and rid not in handbook
                and _is_sqlite_noise_rollout(str(slug), summary)
            )
            is_test = (rid in test_rollout_paths and rid not in rollout_paths) or is_fileless_noise
            meta = _parse_markdown(path.read_text(encoding="utf-8"))[0] if path else {}
            record = MemoryRecord(id=rid, source_agent="agy" if "Antigravity conversation:" in raw + summary else "codex",
                                  slug=str(slug), category="rollout", title=_title(summary, str(slug)),
                                  workspace=str(meta.get("cwd") or ""), summary=summary, raw_memory=raw,
                                  source_file=str(path.relative_to(stage)) if path else None,
                                  created_at=int(generated), updated_at=int(updated), valid_from=int(generated),
                                  consolidated_at=imported_at, last_recalled_at=last_usage,
                                  recall_count=max(v1.get("usage_count") or 0, v2.get("usage_count") or 0),
                                  is_active=0 if is_test else 1, clean_status="archived" if is_test else "active",
                                  valid_to=imported_at if is_test else None, applicability="unknown",
                                  source_sha256=hashlib.sha256(path.read_bytes()).hexdigest() if path else "")
            engine.upsert_record(record, write_markdown=False, preserve_consolidated=True)
            expected_raw[rid], expected_usage[rid] = raw, last_usage

        if raw_conflicts:
            _atomic_text(stage / raw_conflict_path,
                         json.dumps({"version": 1, "entries": raw_conflicts}, ensure_ascii=False, indent=2) + "\n")

        for path in active_files["notes"]:
            text = path.read_text(encoding="utf-8")
            rel = str(path.relative_to(stage))
            source_agent = "agy" if re.search(r"(?im)^source_client:\s*Antigravity\b", text) or "Antigravity conversation:" in text else "codex"
            note_meta, note_body = _parse_markdown(text)
            note_title = _title(note_body, str(note_meta.get("title") or path.stem))
            note_summary = re.sub(r"^#\s+[^\n]+\n+", "", note_body, count=1).strip() or note_body.strip()
            note_created = _parse_filename_iso_timestamp(path.name) or imported_at
            record = MemoryRecord(id=str(uuid.uuid5(uuid.NAMESPACE_URL, rel)), source_agent=source_agent, slug=path.stem,
                                  category="note", title=note_title, summary=note_summary,
                                  source_file=rel, created_at=note_created, updated_at=imported_at,
                                  valid_from=note_created, consolidated_at=imported_at, applicability="unknown",
                                  source_sha256=hashlib.sha256(path.read_bytes()).hexdigest())
            engine.upsert_record(record, write_markdown=False, preserve_consolidated=True)
        for path in active_runbooks:
            text = path.read_text(encoding="utf-8")
            rel = str(path.relative_to(stage))
            rb_meta, rb_body = _parse_markdown(text)
            rb_title = _title(rb_body, str(rb_meta.get("title") or path.parent.name))
            rb_summary = re.sub(r"^#\s+[^\n]+\n+", "", rb_body, count=1).strip() or rb_body.strip()
            rb_created = _parse_filename_iso_timestamp(path.parent.name) or _parse_filename_iso_timestamp(path.name) or imported_at
            record = MemoryRecord(id=str(uuid.uuid5(uuid.NAMESPACE_URL, rel)), source_agent="codex", slug=path.parent.name,
                                  category="runbook", title=rb_title, summary=rb_summary,
                                  source_file=rel, created_at=rb_created, updated_at=imported_at,
                                  valid_from=rb_created, consolidated_at=imported_at, applicability="unknown",
                                  source_sha256=hashlib.sha256(path.read_bytes()).hexdigest())
            engine.upsert_record(record, write_markdown=False, preserve_consolidated=True)
        task_groups = parse_l1_groups(handbook)
        for grp in task_groups:
            title = grp.title
            body = handbook[grp.start:grp.end].partition("\n")[2].strip()
            rid = grp.record_id
            record = MemoryRecord(id=rid, source_agent="codex", slug="task-group-" + uuid.uuid5(uuid.NAMESPACE_URL, title).hex[:12],
                                  category="task_group", title=title, summary=body, source_file="knowledge_base/memory.md",
                                  created_at=imported_at, updated_at=imported_at, valid_from=imported_at, consolidated_at=imported_at,
                                  applicability="unknown", source_sha256=hashlib.sha256((stage / "knowledge_base/memory.md").read_bytes()).hexdigest())
            engine.upsert_record(record, write_markdown=False, preserve_consolidated=True)

        checks: dict[str, dict[str, Any]] = {}
        def check(name: str, condition: bool, expected: Any, actual: Any) -> None:
            checks[name] = {"passed": bool(condition), "expected": expected, "actual": actual}
            if not condition:
                raise ConservationError("migration conservation check failed: " + name)

        expected_tips = list(dict.fromkeys(b for text in summaries for b in section_rule_blocks(text, "General Tips")))
        expected_prefs = list(dict.fromkeys(b for text in summaries for b in section_rule_blocks(text, "User preferences")))
        check("general_tips", tips == expected_tips and engine.get_rules()["tips"] == expected_tips, len(expected_tips), len(tips))
        check("user_preferences", preferences == expected_prefs and engine.get_rules()["preferences"] == expected_prefs, len(expected_prefs), len(preferences))
        records = engine.list_records(status="all", limit=1000000)
        groups = [r for r in records if r.category == "task_group"]
        _, merged_sections = _sections(merged)
        other_sections_preserved = all(not body.strip() or body.strip() in merged_sections.get(name, "")
                                       for text in summaries for name, body in _sections(text)[1].items()
                                       if name not in ("General Tips", "User preferences"))
        check("task_groups", len(groups) == len(task_groups) and engine.read_l1_handbook() == handbook and other_sections_preserved,
              len(task_groups), len(groups))
        rollouts = {r.id: r for r in records if r.category == "rollout"}
        check("rollout_union", set(rollouts) == ids, len(ids), len(rollouts))
        # Check every nonempty source value, not only the value selected for the index.
        # Otherwise a self-consistent selection can conceal a dropped conflicting value.
        archived_raw: dict[tuple[str, str], str] = {}
        if raw_conflicts:
            try:
                conflict_data = json.loads((stage / raw_conflict_path).read_text(encoding="utf-8"))
                entries = conflict_data["entries"]
                if not isinstance(entries, list):
                    raise ValueError("invalid conflict archive")
                for entry in entries:
                    key = (entry["thread_id"], entry["source"])
                    if key in archived_raw:
                        raise ValueError("duplicate conflict archive entry")
                    archived_raw[key] = entry["raw_memory"]
            except (OSError, UnicodeError, ValueError, TypeError, KeyError) as exc:
                raise ConservationError("invalid raw memory conflict archive") from exc
        source_raw_preserved = all(
            not (source_raw := (row.get("raw_memory") or "")).strip()
            or rollouts[rid].raw_memory == source_raw
            or archived_raw.get((rid, "v%d" % generation)) == source_raw
            for generation, database in enumerate(databases, 1)
            for rid, row in database.items()
        )
        check("raw_memory", all(rollouts[k].raw_memory == v for k, v in expected_raw.items()) and source_raw_preserved,
              sum(bool(v) for v in expected_raw.values()), sum(bool(r.raw_memory) for r in rollouts.values()))
        check("last_usage", all(rollouts[k].last_recalled_at == v for k, v in expected_usage.items()),
              sum(v is not None for v in expected_usage.values()), sum(r.last_recalled_at is not None for r in rollouts.values()))
        active_rollouts = [(s, d) for s, d, _ in copied if d.parent == stage / "rollouts"]
        check("rollout_files", all(s.read_bytes() == d.read_bytes() for s, d in active_rollouts) and
              len(list((stage / "rollouts").glob("*.md"))) == len(active_rollouts), len(active_rollouts), len(list((stage / "rollouts").glob("*.md"))))
        notes = [r for r in records if r.category == "note"]
        note_copies = [(s, d) for s, d, _ in copied if d.parent == stage / "notes"]
        check("notes", len(notes) == len(note_copies) and all(s.read_bytes() == d.read_bytes() for s, d in note_copies) and
              {r.source_file for r in notes} == {str(d.relative_to(stage)) for _, d in note_copies}, len(note_copies), len(notes))
        runbooks = [r for r in records if r.category == "runbook"]
        skill_bytes_ok = all((dst / f.relative_to(src)).is_file() and (dst / f.relative_to(src)).read_bytes() == f.read_bytes()
                             for src, dst in runbook_copies for f in src.rglob("*") if f.is_file())
        check("runbooks", len(runbooks) == len(active_runbooks) and skill_bytes_ok,
              len(active_runbooks), len(runbooks))
        archived = [(s, d) for s, d, _ in copied if "archive" in d.relative_to(stage).parts]
        with engine._connect() as conn:
            indexed = [row[0] for row in conn.execute("SELECT id FROM memories_fts")]
        expected_indexed = {r.id for r in records if r.is_active == 1 and r.clean_status == "active"}
        check("archives", all(s.read_bytes() == d.read_bytes() for s, d in archived) and
              all(not (r.source_file or "").startswith("archive/") for r in records if r.is_active and r.clean_status == "active") and
              set(indexed) == expected_indexed and len(indexed) == len(expected_indexed) and
              all(not rollouts[rid].is_active and rollouts[rid].clean_status != "active"
                  for rid in test_rollout_paths if rid in rollouts and rid not in rollout_paths),
              len(archived) + len(retired_runbooks), len(archived) + len(retired_runbooks))
        migrated = StateManager(stage).load()
        check("legacy_state", migrated == legacy, len(legacy["conversations"]), len(migrated["conversations"]))
        links = {"rollout_summaries": "rollouts", "skills": "runbooks", "MEMORY.md": "knowledge_base/memory.md",
                 "index/rollout_summaries": "rollouts", "index/skills": "runbooks", "index/MEMORY.md": "knowledge_base/memory.md",
                 "knowledge_base/rollout_summaries": "rollouts", "knowledge_base/skills": "runbooks"}
        valid_links = sum((stage / name).is_symlink() and (stage / name).resolve() == (stage / dest).resolve() for name, dest in links.items())
        check("compatibility_symlinks", valid_links == len(links), len(links), valid_links)
        conflict_report = [{
            "thread_id": entry["thread_id"], "selected_source": "v1", "archived_source": entry["source"],
            "archive_path": str(raw_conflict_path),
            "selected_sha256": hashlib.sha256(expected_raw[entry["thread_id"]].encode("utf-8")).hexdigest(),
            "archived_sha256": hashlib.sha256(entry["raw_memory"].encode("utf-8")).hexdigest(),
        } for entry in raw_conflicts]
        report = {"imported_at": imported_at, "checks": checks, "passed": True,
                  "raw_memory_conflicts": conflict_report,
                  "counts": {"rollouts": len(rollouts), "rollout_files": len(active_rollouts), "notes": len(notes),
                             "runbooks": len(runbooks), "retired_runbooks": len(retired_runbooks),
                             "task_groups": len(groups), "general_tips": len(tips), "user_preferences": len(preferences)}}
        with _target_locks(target):
            if _target_revision(target, temp, "publish") != initial_revision:
                raise ConservationError("target changed during migration; retry with a fresh snapshot")
            if _target_has_rows(target, temp) and not force_rebuild:
                raise ConservationError("target database is not empty; pass force_rebuild to rebuild")
            # Publish only after conservation passes. Preserve any previous target trees as a rollback backup.
            target.mkdir(parents=True, exist_ok=True)
            for name, dest in (("rollout_summaries", "rollouts"), ("skills", "runbooks"), ("MEMORY.md", "knowledge_base/memory.md")):
                existing = target / name
                if (existing.exists() or existing.is_symlink()) and (not existing.is_symlink() or existing.resolve() != (target / dest).resolve()):
                    raise ConservationError("target compatibility path is occupied: " + str(existing))
            owned = ("index", "knowledge_base", "rollouts", "notes", "runbooks", "archive", "storage")
            sync_old = [p for p in (target / "sync").iterdir() if not p.name.endswith(".lock")]
            sync_new = [p for p in (stage / "sync").iterdir() if not p.name.endswith(".lock")]
            backup = target / (".migration-backup-" + str(time.time_ns()))
            if sync_old or any((target / name).exists() or (target / name).is_symlink() for name in owned):
                report["backup"] = str(backup)
            _atomic_text(stage / "index/migration_report.json", json.dumps(report, ensure_ascii=False, indent=2) + "\n")
            moved_old, moved_new, created_links = [], [], []
            try:
                for name in owned:
                    old = target / name
                    if old.exists() or old.is_symlink():
                        backup.mkdir(exist_ok=True)
                        os.replace(old, backup / name)
                        moved_old.append(name)
                    os.replace(stage / name, old)
                    moved_new.append(name)
                # Preserve the sync directory and lock-file inodes while replacing its data.
                for path in sync_old:
                    name = "sync/" + path.name
                    (backup / "sync").mkdir(parents=True, exist_ok=True)
                    os.replace(path, backup / name)
                    moved_old.append(name)
                for path in sync_new:
                    name = "sync/" + path.name
                    os.replace(path, target / name)
                    moved_new.append(name)
                for name in ("rollout_summaries", "skills", "MEMORY.md"):
                    link = target / name
                    if not link.is_symlink():
                        link.symlink_to(os.readlink(stage / name))
                        created_links.append(link)
            except Exception:
                for link in created_links:
                    link.unlink(missing_ok=True)
                for name in reversed(moved_new):
                    os.replace(target / name, stage / name)
                for name in reversed(moved_old):
                    os.replace(backup / name, target / name)
                raise
            return report
