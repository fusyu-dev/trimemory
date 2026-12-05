from __future__ import annotations

import contextlib
import json
import os
import sqlite3
import stat
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from trimemory.migration import codex_import, migrate_from_codex
from trimemory.models import ConservationError
from trimemory.storage import StorageEngine


class MigrationConflictTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory(prefix="trimemory-conflicts-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.home = self.root / "memory"
        env = patch.dict(os.environ, {
            "HOME": str(self.root),
            "TRIMEMORY_HOME": str(self.home),
            "TRIMEMORY_AGY_BRAIN_DIR": str(self.root / "agy"),
            "TRIMEMORY_CODEX_HOME": str(self.root / "codex"),
        })
        env.start()
        self.addCleanup(env.stop)

    def make_source(self, rows_v1: dict[str, str | None], rows_v2: dict[str, str | None]) -> Path:
        source = self.root / "source"
        source.mkdir()
        for name in ("memories", "memories_v2"):
            directory = source / name
            directory.mkdir()
            (directory / "memory_summary.md").write_text(
                "## User preferences\n\n## General Tips\n\n## What's in Memory\n", encoding="utf-8")
        (source / "memories/MEMORY.md").write_text("# Memory\n", encoding="utf-8")
        schema = ("CREATE TABLE stage1_outputs (thread_id TEXT PRIMARY KEY, source_updated_at INTEGER, "
                  "raw_memory TEXT, rollout_summary TEXT, rollout_slug TEXT, generated_at INTEGER, "
                  "usage_count INTEGER, last_usage INTEGER)")
        for name, rows in (("memories_1.sqlite", rows_v1), ("memories_v2_1.sqlite", rows_v2)):
            with contextlib.closing(sqlite3.connect(str(source / name))) as conn, conn:
                conn.execute(schema)
                conn.executemany("INSERT INTO stage1_outputs VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                                 [(rid, 100, raw, "summary", rid, 90, 0, None) for rid, raw in rows.items()])
        return source

    def test_nonempty_values_and_conflicts_are_preserved_and_reported(self) -> None:
        old = {"empty": "", "null": None, "whitespace": "  \n", "same": "same text",
               "conflict": "private original v1", "v1-only": "old only", "both-empty": ""}
        new = {"empty": "new from v2", "null": "new for null", "whitespace": "new for whitespace",
               "same": "same text", "conflict": "private alternate v2", "v2-only": "new only",
               "both-empty": ""}
        source = self.make_source(old, new)
        report = migrate_from_codex(source_home=source, target_home=self.home)
        self.assertTrue(report["passed"])
        self.assertEqual(len(report["checks"]), 12)
        self.assertTrue(all(check["passed"] for check in report["checks"].values()))
        engine = StorageEngine(self.home)
        for rid, expected in (("empty", "new from v2"), ("null", "new for null"),
                              ("whitespace", "new for whitespace"), ("same", "same text"),
                              ("conflict", "private original v1"), ("v1-only", "old only"),
                              ("v2-only", "new only"), ("both-empty", "")):
            with self.subTest(id=rid):
                self.assertEqual(engine.get_record(rid).raw_memory, expected)

        conflicts = report["raw_memory_conflicts"]
        self.assertEqual(len(conflicts), 1)
        self.assertEqual(conflicts[0]["thread_id"], "conflict")
        self.assertEqual(conflicts[0]["selected_source"], "v1")
        self.assertEqual(conflicts[0]["archived_source"], "v2")
        archive = self.home / conflicts[0]["archive_path"]
        self.assertEqual(json.loads(archive.read_text(encoding="utf-8"))["entries"], [
            {"thread_id": "conflict", "source": "v2", "raw_memory": "private alternate v2"}])
        self.assertEqual(stat.S_IMODE(archive.stat().st_mode) & 0o077, 0)
        self.assertNotIn("private original v1", json.dumps(report))
        self.assertNotIn("private alternate v2", json.dumps(report))
        self.assertEqual(report, json.loads((self.home / "index/migration_report.json").read_text(encoding="utf-8")))

    def test_incomplete_conflict_archive_blocks_publication(self) -> None:
        source = self.make_source({"conflict": "original v1"}, {"conflict": "alternate v2"})
        write = codex_import._atomic_text

        def drop_archived_entry(path: Path, value: str) -> None:
            if path.name == "raw_memory_conflicts.json":
                value = '{"version": 1, "entries": []}\n'
            write(path, value)

        with patch.object(codex_import, "_atomic_text", side_effect=drop_archived_entry):
            with self.assertRaisesRegex(ConservationError, "raw_memory"):
                migrate_from_codex(source_home=source, target_home=self.home)
        self.assertFalse((self.home / "storage/memory.sqlite").exists())
        self.assertFalse((self.home / "index/migration_report.json").exists())


if __name__ == "__main__":
    unittest.main()
