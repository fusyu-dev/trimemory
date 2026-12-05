from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from trimemory.models import MemoryRecord
from trimemory.storage import StorageEngine


class ReindexRecoveryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="trimemory-reindex-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.home = self.root / "memory"
        env = patch.dict(os.environ, {
            "HOME": str(self.root),
            "TRIMEMORY_HOME": str(self.home),
            "TRIMEMORY_AGY_BRAIN_DIR": str(self.root / "agy"),
            "TRIMEMORY_CODEX_HOME": str(self.root / "codex"),
        })
        env.start()
        self.addCleanup(env.stop)
        self.engine = StorageEngine(self.home)

    def record(self) -> MemoryRecord:
        raw = json.dumps({
            "rollout_summary": "old rule",
            "scope": "global",
            "extracted_tips": ["old rule"],
            "extracted_preferences": [],
            "superseded_slugs": ["earlier-record"],
            "revoked_rules": ["previous rule"],
        }, ensure_ascii=False)
        return self.engine.upsert_record(MemoryRecord(
            id="remember-new", source_agent="manual", slug="new", category="tip",
            title="new", summary="old rule", raw_memory=raw,
        ))

    def rebuild_database(self) -> StorageEngine:
        for suffix in ("", "-wal", "-shm"):
            Path(str(self.engine.db_path) + suffix).unlink(missing_ok=True)
        engine = StorageEngine(self.home)
        engine.reindex_from_markdown()
        return engine

    def test_pending_structured_data_survives_database_reconstruction(self) -> None:
        record = self.record()
        path = self.home / record.source_file
        self.assertIn("raw_memory:", path.read_text(encoding="utf-8"))
        rebuilt = self.rebuild_database().get_record(record.id)
        self.assertEqual(rebuilt.raw_memory, record.raw_memory)
        self.assertIsNone(rebuilt.consolidated_at)
        self.assertEqual(json.loads(rebuilt.raw_memory)["superseded_slugs"], ["earlier-record"])

    def test_reconstruction_reconciles_manually_edited_summary(self) -> None:
        record = self.record()
        path = self.home / record.source_file
        path.write_text(path.read_text(encoding="utf-8").replace("\nold rule\n", "\nnew rule\n"), encoding="utf-8")
        self.engine.reindex_from_markdown()
        rebuilt = self.rebuild_database().get_record(record.id)
        data = json.loads(rebuilt.raw_memory)
        self.assertEqual((rebuilt.summary, data["rollout_summary"]), ("new rule", "new rule"))
        self.assertEqual(data["extracted_tips"], [])
        self.assertEqual(data["superseded_slugs"], ["earlier-record"])

    def test_missing_sources_are_reported_without_deleting_database_only_memories(self) -> None:
        record = self.record()
        (self.home / record.source_file).unlink()
        db_only = MemoryRecord(id="db-only", source_agent="codex", slug="db-only", category="rollout",
                               title="db-only", summary="kept", raw_memory="only in database")
        self.engine.upsert_record(db_only, write_markdown=False)
        report = self.engine.reindex_from_markdown()
        self.assertEqual([item["id"] for item in report["missing_sources"]], [record.id])
        self.assertEqual(report["missing_sources"][0]["source_file"], record.source_file)
        self.assertIsNotNone(self.engine.get_record(record.id))
        self.assertEqual(self.engine.get_record("db-only").raw_memory, "only in database")

    def test_clearing_raw_memory_removes_old_recovery_metadata(self) -> None:
        record = self.record()
        record.raw_memory = ""
        saved = self.engine.upsert_record(record)
        self.assertNotIn("raw_memory:", (self.home / saved.source_file).read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
